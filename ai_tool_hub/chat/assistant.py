"""The assistant: the answer schema, the model's instructions and ask(), which builds the question's
catalog context, calls the model and turns its reply into the answer shown in the chat."""
from typing import Literal

from pydantic import BaseModel, Field

from ai_tool_hub.chat.answer_text import (MORE_INFO, NO_ANSWER, RECOMMENDATION_FALLBACK, catalog_like,
                                     plain_text, recommendation_text, strip_catalog_rows)
from ai_tool_hub.chat.catalog_context import PARTIAL_INDEX_NOTE, catalog_index, relevant_rows, row_columns
from ai_tool_hub.constants import FIELDS, is_known
from ai_tool_hub.data_files import read_text
from ai_tool_hub.chat.model_client import generate
from ai_tool_hub.chat.safety import checked_claims, strip_markup
from ai_tool_hub.language.question_matching import asks_for
from ai_tool_hub.language.text_matching import ambiguous_mentions, named_tools


class ModelLimitReached(Exception):
    """The account has used its daily allowance of model calls."""


class Gap(BaseModel):
    tool_id: str | None = None
    mentioned: str = ""
    missing_fields: list[str] = Field(default_factory=list)
    attributes: dict[str, str | None] = Field(default_factory=dict)


class Recommendation(BaseModel):
    tool_id: str | None = None
    reason: str = ""
    details: str = ""


class Answer(BaseModel):
    status: Literal["answered", "clarify", "missing", "outside", "unclear", "license_request"]
    requested_tool_id: str | None = None
    answer: str = Field(min_length=1)
    gaps: list[Gap] = Field(default_factory=list)
    recommendations: list[Recommendation] = Field(default_factory=list)


def strict_answer_schema(schema, fields):
    """Close the answer and gap objects for Groq's constrained decoding."""
    gap = schema["$defs"]["Gap"]
    # The app accepts sparse attributes. In strict mode each visible catalog field
    # gets a nullable slot because open-ended objects are unsupported.
    attribute_value = gap["properties"]["attributes"]["additionalProperties"]
    properties = dict.fromkeys(fields, attribute_value)
    # Missing fields can only name catalog fields the caller may see.
    gap["properties"]["missing_fields"]["items"] = {"type": "string", "enum": list(fields)}
    gap["properties"]["attributes"] = {
        "type": "object", "properties": properties, "required": list(properties), "additionalProperties": False,
    }
    for obj in (schema, *schema["$defs"].values()):
        obj["required"] = list(obj["properties"])
        obj["additionalProperties"] = False
        for prop in obj["properties"].values():
            prop.pop("default", None)
    # Keep the non-empty answer check in Pydantic at the application boundary.
    schema["properties"]["answer"].pop("minLength", None)
    return schema


INSTRUCTIONS = read_text("prompts/assistant_instructions.txt")


def ask(config, catalog, history, question, on_wait=None):
    """Answer one chat question with the model, grounded in the catalog the user may see."""
    columns = [key for key in FIELDS if not catalog or key in catalog[0]]
    history = [{"role": message["role"], "content": message["content"][:750]} for message in history[-4:]]
    ambiguous = ambiguous_mentions(question, catalog)
    detail_columns, recommending = row_columns(question, columns)
    rows, complete = relevant_rows(catalog, detail_columns, history, question, ambiguous)
    catalog_for_model = {"columns": ["id", *detail_columns], "rows": rows}
    index_complete = True
    if not complete:
        index_columns, index, index_complete = catalog_index(catalog, columns)
        catalog_for_model.update(index_columns=index_columns, index=index, index_complete=index_complete,
                                 index_total=len(catalog))
    # The model refers to tools by short row ids, and only to tools it was given (rows or index).
    given = {row[0] for row in rows} | {row[0] for row in catalog_for_model.get("index", [])}
    short_ids = {str(number): tool["id"] for number, tool in enumerate(catalog, 1) if str(number) in given}
    number_of = {tool_id: number for number, tool_id in short_ids.items()}
    data = {"catalog": catalog_for_model, "history": history[-8:], "question": question, "gap_fields": columns}
    if ambiguous:
        data["ambiguous"] = [
            {"name": name, "options": [number_of[tool["id"]] for tool in tools if tool["id"] in number_of]}
            for name, tools in ambiguous]
    result = generate(config, Answer, INSTRUCTIONS, data, on_wait,
                      strict_schema=lambda schema: strict_answer_schema(schema, columns))
    _finish(result, question, catalog, short_ids, recommending)
    if not index_complete and result.status == "answered" and PARTIAL_INDEX_NOTE not in result.answer:
        result.answer = f"{result.answer.rstrip()} {PARTIAL_INDEX_NOTE}"
    result.requested_tool_id = short_ids.get(result.requested_tool_id or "")
    for gap in result.gaps:
        gap.tool_id = short_ids.get(gap.tool_id or "")
        gap.missing_fields = [field for field in gap.missing_fields if field in columns]
        gap.attributes = {key: value for key, value in gap.attributes.items() if key in columns}
    return result


def _finish(result, question, catalog, short_ids, recommending):
    """Turn the model's reply into the text shown in the chat: plain text, no pasted catalog rows,
    recommendations written by the app, and the official website for an answer about one tool."""
    # Whatever an instruction in the question or the catalog asked for: no images, HTML or foreign
    # links, no license the catalog does not record and no approval the model cannot know.
    websites = [tool.get("website", "") for tool in catalog]
    for item in result.recommendations:
        item.reason = checked_claims(strip_markup(item.reason, websites), question, catalog)
        item.details = checked_claims(strip_markup(item.details, websites), question, catalog)
    result.answer = plain_text(checked_claims(strip_markup(result.answer, websites), question, catalog))
    if not result.answer:
        result.status, result.answer = "clarify", NO_ANSWER
    if not asks_for(question, "all_details"):
        stripped = strip_catalog_rows(result.answer, catalog)
        # A license request keeps its status: the app writes its own text for it.
        if stripped is None and not result.recommendations and result.status != "license_request":
            # Only rows were pasted: describe the one tool the question names, or ask to be more specific.
            named = named_tools(question, catalog)
            if len(named) == 1 and is_known(named[0].get("description", "")):
                stripped = f"{named[0]['name']}: {named[0]['description']}"
            else:
                result.status, stripped = "clarify", RECOMMENDATION_FALLBACK if recommending else NO_ANSWER
        result.answer = stripped or result.answer
    composed, picked = None, []
    if result.status == "answered" and (result.recommendations or recommending):
        composed, picked = recommendation_text(result, catalog, short_ids)
        if composed:
            result.answer = composed
        elif result.recommendations or catalog_like(result.answer) or (
                recommending and not named_tools(question, catalog)):
            # An unusable recommendation does not show that the catalog lacks a suitable tool.
            result.status, result.answer = "clarify", RECOMMENDATION_FALLBACK
    if not composed and result.status in ("answered", "missing"):
        # An answer about one tool points to its official website for more.
        named = named_tools(question, catalog)
        website = named[0].get("website", "") if len(named) == 1 else ""
        if website and website.rstrip("/") not in result.answer:
            result.answer = f"{result.answer.rstrip()}\n\n{MORE_INFO.format(website)}"
    # From here on the recommendations are the tools shown, with their catalog IDs.
    result.recommendations = [Recommendation(tool_id=tool["id"], reason=reason) for tool, reason in picked]
