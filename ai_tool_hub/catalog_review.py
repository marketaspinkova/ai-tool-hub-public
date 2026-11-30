"""Nightly catalog review.

An agent reads the day's chat questions, the open catalog gaps and the whole catalog, checks the tools
against official sources on the web, and proposes changes. By default the agent is Codex CLI signed in
with the owner's ChatGPT account (`codex login`); the OpenAI API is the alternative for a server
without that sign-in. The app validates the proposals and saves only safe ones: public facts of
existing tools (description, license model, list price, tips, limits, website) and at most a few new
tools, each with at least one source. The company license is an internal fact: it is never sent to the
agent and never changed.

Run it once a night, for example from cron:

    python -m ai_tool_hub.catalog_review              # review and save
    python -m ai_tool_hub.catalog_review --dry-run    # review and report only
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from ai_tool_hub.access import ADMIN
from ai_tool_hub.constants import (CATEGORIES, FIELDS, LICENSE_UNAVAILABLE, PRICING_OPTIONS, UNVERIFIED,
                                   is_web_address)
from ai_tool_hub.data_files import read_text
from ai_tool_hub.notifications import send_email
from ai_tool_hub.review_report import FIELD_LABELS, REVIEWER, report
from ai_tool_hub.storage import Store

# Public facts only: the company license is never sent to the agent. The price is the public list price.
PUBLIC_FIELDS = tuple(field for field in FIELDS if field != "company_license")
EDITABLE = tuple(field for field in PUBLIC_FIELDS if field not in ("name", "category", "other_categories"))
PRICING = tuple(option for option in PRICING_OPTIONS if option != UNVERIFIED)
MAX_LENGTH = {"name": 80, "description": 700, "price": 300, "tips": 600, "limits": 600, "website": 200}
# The app dates every list price it saves ("Ceník 11/2026."), so the reader sees how current it is.
PRICE_DATE = "Ceník "
# Signs of a link or formatting, which catalog text must not contain.
MARKUP = ("http://", "https://", "www.", "<", ">", "**", "](")
MAX_UPDATES, MAX_NEW_TOOLS = 60, 5
MAX_QUESTIONS = 300

INSTRUCTIONS = read_text("prompts/catalog_review_instructions.txt")

SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["updates", "new_tools", "resolved_gaps"],
    "properties": {
        "updates": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["tool", "field", "value", "reason", "sources"],
            "properties": {"tool": {"type": "string"}, "field": {"type": "string", "enum": list(EDITABLE)},
                           "value": {"type": "string"}, "reason": {"type": "string"},
                           "sources": {"type": "array", "items": {"type": "string"}}}}},
        "new_tools": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["name", "category", "description", "pricing", "price", "tips", "limits", "website",
                         "reason", "sources"],
            "properties": {"name": {"type": "string"}, "category": {"type": "string", "enum": list(CATEGORIES)},
                           "description": {"type": "string"}, "pricing": {"type": "string", "enum": list(PRICING)},
                           "price": {"type": "string"},
                           "tips": {"type": "string"}, "limits": {"type": "string"}, "website": {"type": "string"},
                           "reason": {"type": "string"}, "sources": {"type": "array", "items": {"type": "string"}}}}},
        "resolved_gaps": {"type": "array", "items": {"type": "string"}},
    },
}


# --- Data ---------------------------------------------------------------------------------

def collect(store, since):
    """The questions since `since` (masked when they were stored), the open gaps and the public catalog."""
    questions = store.chat_events(since)[:MAX_QUESTIONS]
    gaps = list(reversed(store.open_gaps()))  # oldest first
    edited = store.edited_fields()
    return {
        "today": datetime.now(timezone.utc).date().isoformat(),
        "questions": [{"question": row["question"] or "", "answer": (row["answer"] or "")[:500],
                       "outcome": row["outcome"] or ""} for row in reversed(questions)],
        "gaps": [{key: row[key] or "" for key in ("id", "tool", "mentioned", "field", "reason", "question")}
                 for row in gaps],
        "catalog": [{key: tool.get(key, "") for key in PUBLIC_FIELDS} for tool in store.catalog()],
        "categories": list(CATEGORIES), "pricing_options": list(PRICING),
        # Fields a person saved in the app: the review reports a different value but keeps theirs.
        # Not sent to the agent.
        "edited": {tool["name"]: sorted(edited.get(tool["id"], ())) for tool in store.catalog()
                   if edited.get(tool["id"])},
    }


def batches(data, size):
    """One payload per batch of tools to verify; the questions and gaps go with the first batch."""
    names = [tool["name"] for tool in data["catalog"]]
    for start in range(0, max(len(names), 1), size):
        first = start == 0
        yield {**{key: value for key, value in data.items() if key != "edited"}, "check": names[start:start + size],
               "questions": data["questions"] if first else [], "gaps": data["gaps"] if first else []}


# --- Agents -------------------------------------------------------------------------------

# Keep executable lookup, the saved Codex sign-in, and basic platform settings.
# In particular, database URLs, API keys, and other application settings stay in Python.
CODEX_ENV_KEYS = (
    "PATH", "HOME", "CODEX_HOME", "USERPROFILE", "SYSTEMROOT", "WINDIR",
    "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE",
)

def run_codex(payload, timeout):
    """Codex CLI with the saved sign-in (a ChatGPT account after `codex login`), read-only, with live web search."""
    with tempfile.TemporaryDirectory() as folder:
        folder = Path(folder)
        (folder / "input.json").write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        (folder / "schema.json").write_text(json.dumps(SCHEMA), encoding="utf-8")
        executable = os.getenv("CODEX_BIN", "codex")
        if os.path.dirname(executable):
            executable = os.path.abspath(executable)
        env = {key: os.environ[key] for key in CODEX_ENV_KEYS if key in os.environ}
        command = [executable, "exec", "--skip-git-repo-check", "--ephemeral",
                   "--sandbox", "read-only", "-c", 'approval_policy="never"', "-c", 'web_search="live"',
                   "-C", str(folder),
                   "--output-schema", str(folder / "schema.json"), "-o", str(folder / "output.json")]
        if os.getenv("REVIEW_MODEL"):
            command += ["-m", os.environ["REVIEW_MODEL"]]
        command.append(INSTRUCTIONS + "\nThe data is in input.json in the working directory. "
                       "Reply with the JSON result only.")
        subprocess.run(command, cwd=folder, env=env, check=True, timeout=timeout, stdin=subprocess.DEVNULL,
                       capture_output=True, text=True)
        return json.loads((folder / "output.json").read_text(encoding="utf-8"))


def run_openai(payload, timeout):
    """The OpenAI Responses API with web search; needs OPENAI_API_KEY and REVIEW_MODEL (billed per use)."""
    body = {"model": os.environ["REVIEW_MODEL"], "instructions": INSTRUCTIONS, "tools": [{"type": "web_search"}],
            "input": json.dumps(payload, ensure_ascii=False),
            "text": {"format": {"type": "json_schema", "name": "catalog_review", "schema": SCHEMA, "strict": True}}}
    request = Request("https://api.openai.com/v1/responses", json.dumps(body).encode(), method="POST",
                      headers={"Authorization": "Bearer " + os.environ["OPENAI_API_KEY"],
                               "Content-Type": "application/json"})
    with urlopen(request, timeout=timeout) as response:
        result = json.load(response)
    text = "".join(part.get("text", "") for item in result.get("output", []) if item.get("type") == "message"
                   for part in item.get("content", []) if part.get("type") == "output_text")
    return json.loads(text)


AGENTS = {"codex": run_codex, "openai": run_openai}


# --- Validation ---------------------------------------------------------------------------

def without_price_date(price):
    """The price without the app's date at its end ("… Ceník 11/2026.")."""
    head, marker, date = price.rstrip().rpartition(PRICE_DATE)
    month, slash, year = date.removesuffix(".").partition("/")
    dated = marker and slash and month.isdigit() and len(month) <= 2 and year.isdigit() and len(year) == 4
    return head.rstrip() if dated else price


def _clean_text(field, value):
    """The value, or a reason why it cannot be saved."""
    value = " ".join(str(value).split()) if field != "website" else str(value).strip()
    if field == "website":
        return (value, None) if is_web_address(value) else (value, "neplatná adresa webu")
    if field == "pricing":
        return (value, None) if value in PRICING else (value, "neplatný licenční model")
    if field == "price" and value:
        value = without_price_date(value).rstrip(" .") + "."
        if not any(char.isdigit() for char in value) and "individuál" not in value:
            return value, "cena bez částky"
        value += datetime.now(timezone.utc).strftime(" Ceník %m/%Y.")
    if not value and field in ("name", "description", "price"):  # a review never clears a price
        return value, "prázdná hodnota"
    if len(value) > MAX_LENGTH[field]:
        return value, f"text je delší než {MAX_LENGTH[field]} znaků"
    if any(mark in value for mark in MARKUP):
        return value, "text obsahuje odkaz nebo formátování"
    return value, None


def _sources(item):
    return [source for source in item.get("sources", [])
            if isinstance(source, str) and is_web_address(source, max_length=500, forbidden="\"'<>")]


def validate(proposal, data):
    """Split the agent's proposal into safe changes and rejected items with their reasons."""
    tools = {tool["name"].casefold(): tool for tool in data["catalog"]}
    updates, new_tools, rejected = {}, [], []
    for item in proposal.get("updates", []):
        tool, field = tools.get(str(item.get("tool", "")).casefold()), item.get("field")
        what = f"{item.get('tool')} · {FIELD_LABELS.get(field, field)}"
        value, problem = _clean_text(field, item.get("value", "")) if field in EDITABLE else (None, "nepovolené pole")
        sources = _sources(item)
        problem = problem or ("nástroj není v katalogu" if not tool else None) or (
            "chybí zdroj" if not sources else None)
        unchanged = bool(tool) and (value == tool.get(field, "") or (
            field == "price" and without_price_date(value) == without_price_date(tool.get(field, ""))))
        if not problem and (unchanged or field in updates.get(tool["name"], {})):
            continue  # no change, or a second proposal for the same field
        if not problem and sum(len(fields) for fields in updates.values()) >= MAX_UPDATES:
            problem = f"překročen limit {MAX_UPDATES} změn za běh"
        if problem:
            rejected.append((what, problem))
            continue
        updates.setdefault(tool["name"], {})[field] = (value, sources, str(item.get("reason", ""))[:300])
    names = set(tools)
    for item in proposal.get("new_tools", []):
        name, problem = _clean_text("name", item.get("name", ""))
        fields = {}
        for field in ("description", "tips", "limits", "pricing", "price", "website"):
            if field in ("website", "price") and not item.get(field):
                fields[field] = ""
                continue
            fields[field], issue = _clean_text(field, item.get(field, ""))
            problem = problem or issue
        if item.get("category") not in CATEGORIES:
            problem = problem or "neplatná kategorie"
        if name.casefold() in names:
            problem = problem or "nástroj už v katalogu je"
        if not _sources(item):
            problem = problem or "chybí zdroj"
        if not problem and len(new_tools) >= MAX_NEW_TOOLS:
            problem = f"překročen limit {MAX_NEW_TOOLS} nových nástrojů za běh"
        if problem:
            rejected.append((f"nový nástroj {name}", problem))
            continue
        names.add(name.casefold())
        new_tools.append({"name": name, "category": item["category"], **fields, "sources": _sources(item),
                          "reason": str(item.get("reason", ""))[:300]})
    proposed = [gap_id for gap_id in dict.fromkeys(proposal.get("resolved_gaps", [])) if isinstance(gap_id, str)]
    return {"updates": updates, "new_tools": new_tools, "proposed_gaps": proposed, "rejected": rejected,
            "resolved_gaps": resolved_gaps(proposed, updates, new_tools, data["gaps"])}


def resolved_gaps(gap_ids, updates, new_tools, gaps):
    """The proposed gaps that the saved changes answer: a gap of an existing tool needs a change of
    exactly its missing field (any change when the gap names no field); a gap naming a tool that is
    not in the catalog needs that tool to be added."""
    changed = {name.casefold(): set(fields) for name, fields in updates.items()}
    added = {tool["name"].casefold() for tool in new_tools}
    gaps = {gap["id"]: gap for gap in gaps}
    resolved = []
    for gap_id in gap_ids:
        gap = gaps.get(gap_id)
        if not gap:
            continue
        if gap["tool"]:
            fields = changed.get(gap["tool"].casefold(), set())
            if (gap["field"] in fields) if gap["field"] else fields:
                resolved.append(gap_id)
        elif gap["mentioned"] and gap["mentioned"].casefold() in added:
            resolved.append(gap_id)
    return resolved


def merge(results, data):
    """Combine the validated results of several batches. The limits apply to the whole run, and gaps
    are resolved against the changes that will actually be saved."""
    merged = {"updates": {}, "new_tools": [], "resolved_gaps": [], "rejected": []}
    proposed, count = [], 0
    for result in results:
        for name, fields in result["updates"].items():
            for field, change in fields.items():
                saved = merged["updates"].setdefault(name, {})
                if field in saved:
                    continue  # the first batch's proposal for a field wins
                if count >= MAX_UPDATES:
                    merged["rejected"].append((f"{name} · {FIELD_LABELS[field]}",
                                               f"překročen limit {MAX_UPDATES} změn za běh"))
                    continue
                saved[field] = change
                count += 1
        known = {tool["name"].casefold() for tool in merged["new_tools"]}
        for tool in result["new_tools"]:
            if tool["name"].casefold() in known:
                continue
            if len(merged["new_tools"]) >= MAX_NEW_TOOLS:
                merged["rejected"].append((f"nový nástroj {tool['name']}",
                                           f"překročen limit {MAX_NEW_TOOLS} nových nástrojů za běh"))
                continue
            merged["new_tools"].append(tool)
            known.add(tool["name"].casefold())
        proposed += [gap for gap in result.get("proposed_gaps", result["resolved_gaps"]) if gap not in proposed]
        merged["rejected"] += result["rejected"]
    merged["updates"], merged["edited"] = keep_edited(merged["updates"], data.get("edited", {}))
    merged["proposed_gaps"] = proposed
    merged["resolved_gaps"] = resolved_gaps(proposed, merged["updates"], merged["new_tools"], data["gaps"])
    return merged


def keep_edited(updates, edited):
    """Split the updates into those to save and those of fields a person saved in the app, which are
    only reported. Tools left without a change drop out of both."""
    keep, held = {}, {}
    for name, fields in updates.items():
        for field, change in fields.items():
            (held if field in edited.get(name, ()) else keep).setdefault(name, {})[field] = change
    return keep, held


# --- Saving and the report -------------------------------------------------------------------

def apply(store, changes, data):
    """Save the validated changes. Only the changed columns are written, by tool ID, and each only if
    it still has the value the agent saw and no person has saved it in the app (checked again at write
    time, see Store.update_tool_fields), so an edit made in the app during the run is kept. Fields not
    written are reported as skipped; gaps are resolved by the saved changes only, so theirs stay open."""
    seen = {tool["name"]: tool for tool in data["catalog"]}
    ids = {tool["name"]: tool["id"] for tool in store.catalog()}
    saved, skipped = {}, []
    for name, fields in changes["updates"].items():
        written = []
        if name in ids:  # a tool renamed or deleted in the app during the run is skipped
            expected_and_new = {field: (seen[name].get(field, ""), value) for field, (value, _s, _r) in fields.items()}
            written = store.update_tool_fields(ADMIN, ids[name], expected_and_new)
        saved[name] = {field: fields[field] for field in written}
        skipped += [f"{name} · {FIELD_LABELS[field]}" for field in fields if field not in written]
    for tool in changes["new_tools"]:
        store.save_tool(ADMIN, {**{key: tool.get(key, "") for key in PUBLIC_FIELDS},
                                "company_license": LICENSE_UNAVAILABLE}, by_person=False)
    changes["updates"] = {name: fields for name, fields in saved.items() if fields}
    changes["skipped"] = skipped
    changes["resolved_gaps"] = resolved_gaps(changes["proposed_gaps"], changes["updates"], changes["new_tools"],
                                             data["gaps"])
    store.resolve_gaps(changes["resolved_gaps"])


def load_secrets(path):
    if not path or not Path(path).is_file():
        return {}
    import tomllib
    with open(path, "rb") as file:
        return tomllib.load(file)


def main(argv=None, store=None):
    parser = argparse.ArgumentParser(description="Nightly review of the AI Tool Hub catalog.")
    parser.add_argument("--agent", choices=sorted(AGENTS), default=os.getenv("REVIEW_AGENT", "codex"))
    parser.add_argument("--hours", type=int, default=24, help="questions from the last N hours (default 24)")
    parser.add_argument("--batch", type=int, default=int(os.getenv("REVIEW_BATCH", "15")),
                        help="tools verified per agent run (default 15)")
    parser.add_argument("--timeout", type=int, default=1800, help="seconds per agent run (default 1800)")
    parser.add_argument("--dry-run", action="store_true", help="report the changes without saving them")
    parser.add_argument("--secrets", default=".streamlit/secrets.toml",
                        help="Streamlit secrets with DATABASE_URL and [email] (optional)")
    args = parser.parse_args(argv)

    secrets = load_secrets(args.secrets)
    if store is None:
        store = Store(os.getenv("DATABASE_URL") or secrets.get("DATABASE_URL", ""))
        store.init()
    since = (datetime.now(timezone.utc) - timedelta(hours=args.hours)).isoformat(timespec="microseconds")
    data = collect(store, since)
    results, errors = [], []
    for payload in batches(data, max(args.batch, 1)):
        try:
            results.append(validate(AGENTS[args.agent](payload, args.timeout), data))
        except (OSError, subprocess.SubprocessError, HTTPError, URLError, KeyError, ValueError) as exc:
            detail = exc.stderr[-300:] if isinstance(exc, subprocess.CalledProcessError) and exc.stderr else exc
            errors.append(f"{type(exc).__name__}: {detail}")
    changes = merge(results, data)
    if not args.dry_run:
        apply(store, changes, data)
    text = report(changes, data, dry_run=args.dry_run, errors=errors)
    outcome = "error" if errors and not results else "dry-run" if args.dry_run else "applied"
    store.log_catalog_review(REVIEWER, text, outcome)
    email = secrets.get("email") or {}
    send_email(email, email.get("recipient"), "Noční kontrola katalogu", text)
    print(text)
    return 1 if errors and not results else 0


if __name__ == "__main__":
    sys.exit(main())
