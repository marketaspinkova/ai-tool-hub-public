"""The call to the model provider: one JSON answer, with the app's model queue.

Groq and other OpenAI-compatible providers are called with the Chat Completions API. Calls wait
their turn in a queue, a refusal for the provider's per-minute limit is retried, and invalid JSON
from the model is recovered or asked for once more. Errors reach the user as ValueError messages.
"""
import json
import logging
import math
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from pydantic import ValidationError

logger = logging.getLogger(__name__)

GROQ_STRICT_MODELS = {"openai/gpt-oss-20b", "openai/gpt-oss-120b"}
REASONING_EFFORTS = ("low", "medium", "high")
PROVIDERS = {"api.groq.com": "Groq", "openrouter.ai": "OpenRouter"}


# The model queue. On Groq's free plan one question uses most of the per-minute token limit, so the
# app's model calls wait their turn (MODEL_CONCURRENCY at a time, default 1), and a call refused for
# the per-minute limit waits as long as the provider asks and tries again, within MODEL_QUEUE_SECONDS.
QUEUE_SECONDS = 120
_slots = {}
_slots_lock = threading.Lock()
WAITING_IN_QUEUE = "Model teď odpovídá jinému dotazu, váš dotaz čeká ve frontě…"
WAITING_FOR_LIMIT = "Model je vytížený, zkusím to znovu za {} s…"
BUSY = ("Model je teď vytížený a odpověď se nepodařilo získat ani po {} s čekání. "
        "Zkuste to prosím za chvíli.")
DAILY_LIMIT = ("Denní limit modelu u poskytovatele je vyčerpaný. Seznamy nástrojů a dotazy na licence "
               "fungují dál, ostatní dotazy zkuste prosím zítra.")


def _setting(config, key, default):
    try:
        return max(1, int(config.get(key) or default))
    except (TypeError, ValueError):
        return default


def _model_slots(count):
    with _slots_lock:
        return _slots.setdefault(count, threading.BoundedSemaphore(count))


def _is_request_id(value):
    """A Groq request ID (req_ and up to 96 letters, digits, - or _), safe to write to the log."""
    rest = value.removeprefix("req_")
    return (value.startswith("req_") and 1 <= len(rest) <= 96
            and all(char.isascii() and (char.isalnum() or char in "-_") for char in rest))


def _retry_after(exc, error):
    """Seconds the provider asks to wait: the retry-after header, or "try again in 1m7.5s" in the message."""
    try:
        return float(exc.headers.get("retry-after"))
    except (AttributeError, TypeError, ValueError):
        pass
    _, found, rest = str(error.get("message", "")).partition("try again in ")
    minutes, _, seconds = rest.partition("s")[0].rpartition("m")
    try:
        return int(minutes or 0) * 60 + float(seconds) if found else None
    except ValueError:
        return None


def generate(config, schema, instructions, data, on_wait=None, strict_schema=None):
    """Ask the model for JSON matching schema (a Pydantic model), waiting in the app's model queue.
    on_wait(text) shows the user why it waits. strict_schema(json_schema) returns the closed schema for
    providers with constrained decoding (Groq's GPT-OSS); without it, JSON mode is used."""
    wait = _setting(config, "MODEL_QUEUE_SECONDS", QUEUE_SECONDS)
    deadline = time.monotonic() + wait
    slots = _model_slots(_setting(config, "MODEL_CONCURRENCY", 1))
    if not slots.acquire(blocking=False):
        if on_wait:
            on_wait(WAITING_IN_QUEUE)
        if not slots.acquire(timeout=wait):
            raise ValueError(BUSY.format(wait))
    try:
        return _generate(config, schema, instructions, data, on_wait, strict_schema, deadline, wait)
    finally:
        slots.release()


def _generate(config, schema, instructions, data, on_wait, strict_schema, deadline, wait):
    req, provider = _request(config, schema, instructions, data, strict_schema)
    json_retried, refusals = False, 0
    while True:
        try:
            with urlopen(req, timeout=45) as result:
                return _read_model_answer(result, schema, provider)
        except HTTPError as exc:
            if exc.code == 429:
                refusals += 1
                _wait_for_limit(exc, refusals, on_wait, deadline, wait)
                continue
            if exc.code == 400:
                _, code, error = _error_details(exc)
                if code == "json_validate_failed":
                    # The model wrote invalid JSON in JSON mode. Groq returns what it generated: use it
                    # when it fits the schema, otherwise ask once more (the failure is usually random).
                    try:
                        return schema.model_validate_json(error.get("failed_generation") or "")
                    except (ValidationError, ValueError):
                        if not json_retried:
                            json_retried = True
                            continue
                    raise ValueError("Model nevrátil odpověď v platném formátu. Zkuste dotaz znovu.") from exc
                detail = f" ({code})" if code else ""
                raise ValueError(f"{provider}: HTTP 400{detail}. Služba požadavek odmítla.") from exc
            raise _refusal(exc, provider) from exc
        except (URLError, TimeoutError, KeyError, IndexError, TypeError, ValidationError, ValueError) as exc:
            raise ValueError("Model nevrátil použitelnou odpověď. Zkuste dotaz znovu.") from exc


def _request(config, schema, instructions, data, strict_schema):
    """The Chat Completions request for one question, and the provider's name for messages."""
    if not config["MODEL_API_KEY"]:
        raise ValueError("Pro volání modelu nastavte MODEL_API_KEY v nastavení aplikace.")
    model = config["MODEL_ID"]
    host = urlsplit(config["MODEL_BASE_URL"]).hostname
    provider = PROVIDERS.get(host, "Poskytovatel")
    json_schema = schema.model_json_schema()
    if strict_schema and provider == "Groq" and model in GROQ_STRICT_MODELS:
        response_format = {"type": "json_schema", "json_schema": {
            "name": "catalog_answer", "strict": True, "schema": strict_schema(json_schema),
        }}
        system = (instructions + " Use null for unknown tool IDs and unreported gap attributes, "
                  "an empty string for an unmentioned name, and empty arrays when there are no items.")
    else:
        response_format = {"type": "json_object"}
        system = instructions + " Return only JSON matching this schema: " + json.dumps(json_schema)
    messages = [{"role": "system", "content": system},
                {"role": "user", "content": json.dumps(data, ensure_ascii=False, separators=(",", ":"))}]
    body = {"model": model, "messages": messages, "response_format": response_format}
    # gpt-oss thinks before it answers; answers from the catalog need little of it, and a lower
    # effort is faster and leaves more of the per-minute token limit (reasoning tokens count too).
    effort = str(config.get("MODEL_REASONING_EFFORT") or "").strip().lower()
    if provider == "Groq" and model in GROQ_STRICT_MODELS and effort in REASONING_EFFORTS:
        body["reasoning_effort"] = effort
    key = config["MODEL_API_KEY"].strip()
    if (provider == "OpenRouter" and key.startswith("gsk_")) or (provider == "Groq" and key.startswith("sk-or-")):
        raise ValueError("Klíč a adresa API patří různým poskytovatelům. Zkontrolujte MODEL_BASE_URL a MODEL_API_KEY.")
    req = Request(
        config["MODEL_BASE_URL"].rstrip("/") + "/chat/completions",
        data=json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "AI-Tool-Hub/1.0",
        },
    )
    return req, provider


def _wait_for_limit(exc, refusals, on_wait, deadline, wait):
    """Wait as long as the provider asks after a refusal for its per-minute limit (otherwise 2, 4,
    8 … s, at most 20). The daily limit, or a wait past the deadline, ends the call with a message."""
    _, _, error = _error_details(exc)
    if any(mark in str(error.get("message", "")) for mark in ("per day", "(TPD)", "(RPD)")):
        raise ValueError(DAILY_LIMIT) from exc
    delay = _retry_after(exc, error) or min(2 ** refusals, 20)
    if time.monotonic() + delay > deadline:
        raise ValueError(BUSY.format(wait)) from exc
    if on_wait:
        on_wait(WAITING_FOR_LIMIT.format(math.ceil(delay)))
    time.sleep(delay)


def _refusal(exc, provider):
    """A user-facing error for an HTTP refusal other than the rate limit and invalid JSON."""
    if exc.code == 403:
        raw, code, _ = _error_details(exc)
        hint = "Služba neposkytla rozpoznaný důvod odmítnutí."
        if provider == "Groq" and code == "model_permission_blocked_org":
            hint = "Model je blokovaný v nastavení organizace (Organization → Limits)."
        elif provider == "Groq" and code == "model_permission_blocked_project":
            hint = "Model je blokovaný v nastavení projektu (Projects → Limits)."
        elif raw.lstrip().startswith(b"<"):
            hint = "Server vrátil webovou stránku místo odpovědi API."
        return ValueError(f"{provider}: HTTP 403. {hint}")
    if exc.code == 413:
        return ValueError("Dotaz překročil velikost požadavku na model. Zkuste nový rozhovor nebo upřesněte nástroj.")
    return ValueError(f"Služba modelu vrátila chybu HTTP {exc.code}.")


def _log_invalid_model_response(provider, reason, response, payload=None):
    """Log only fixed diagnostic labels and a validated Groq request ID."""
    request_id = None
    if provider == "Groq":
        headers = getattr(response, "headers", {})
        metadata = payload.get("x_groq") if isinstance(payload, dict) else None
        candidates = (headers.get("x-request-id"), headers.get("x-groq-request-id"),
                      metadata.get("id") if isinstance(metadata, dict) else None)
        request_id = next((value for value in candidates if isinstance(value, str)
                           and _is_request_id(value)), None)
    logger.warning("Model response validation failed: provider=%s reason=%s request_id=%s",
                   provider, reason, request_id or "unavailable")


def _read_model_answer(response, schema, provider):
    try:
        payload = json.load(response)
    except (ValueError, UnicodeError):
        _log_invalid_model_response(provider, "invalid_response_json", response)
        raise

    try:
        message = payload["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        _log_invalid_model_response(provider, "invalid_response_structure", response, payload)
        raise

    content = message.get("content") if isinstance(message, dict) else None
    try:
        return schema.model_validate_json(content)
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_context=False, include_url=False)
        if content is None or content == "":
            reason = "missing_content"
        elif any(error["type"] == "json_invalid" for error in errors):
            reason = "invalid_json"
        elif any(error["loc"] == ("answer",) and error["type"] == "string_too_short" for error in errors):
            reason = "empty_answer"
        else:
            reason = "invalid_schema"
        _log_invalid_model_response(provider, reason, response, payload)
        raise


def _error_details(exc):
    """Raw body, error code and error object of a provider's HTTP error, as far as they can be read."""
    with exc:
        raw = exc.read(65536) or b""
    try:
        details = json.loads(raw)
    except (ValueError, UnicodeError):
        details = {}
    error = details.get("error") if isinstance(details, dict) else None
    error = error if isinstance(error, dict) else {}
    code = error.get("code")
    return raw, code if isinstance(code, str) else None, error
