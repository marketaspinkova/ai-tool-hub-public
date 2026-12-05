# AI Tool Hub

Live app: https://ai-tool-catalogue.streamlit.app/

AI Tool Hub is a Czech-language Streamlit application for finding AI tools, checking company license availability, and submitting license requests. The sample catalog contains illustrative license information. Catalog entries and submitted requests are shared across sessions. Use fictional data in the demo.

## Features

- **Catalog:** a searchable list of AI tools in 12 categories, shown as tiles. Each tool has a description, license model, company license, tips, limits and official website; licensed tools come first. Managers and the administrator add and edit tools.
- **Chat:** an assistant that answers questions in Czech from the current catalog, so a saved change shows up in the next answer. Recommendations name up to three tools, licensed ones first. Frequent questions (licenses, lists by category, greetings) are answered without the model.
- **License requests:** a short interview in the chat, started from a paid tool in the catalog or by asking. The chat asks what the tool is for and how often it will be used, builds a structured justification and sends it to the applicant's manager.
- **Decisions:** the "Ke zpracování" page, where the manager or the administrator approves or rejects requests; a rejection needs a reason.
- **Unanswered questions:** a way to get a person's answer when the chat does not help. "Nevyřešeno, odeslat dotaz" sends the question to the manager, whose answer appears in the user's "Moje dotazy".
- **Administration:** an overview for the administrator, a manager with extra views: requests, chat conversations, unanswered questions and the catalog review reports, each with its numbers.
- **Nightly catalog review:** a scheduled Codex task that checks the catalog against official sources and the day's questions, and proposes changes for a person to approve; approved changes are applied on the next deployment. See [Nightly catalog review](#nightly-catalog-review).

## Project structure

| Path | Contents |
| --- | --- |
| `app.py` | Entry point: sign-in, navigation by role, error handling |
| `ai_tool_hub/ui/` | The Streamlit pages: `catalog.py` (browsing, editing, license request dialogue), `chat.py` (chat, feedback, question history), `requests.py` (my licenses and the decision queue), `admin.py` (activity view), `auth.py` (sign-in, browser sessions), `context.py` (what every page receives, settings, email helpers) |
| `ai_tool_hub/chat/` | Answering a chat question: `routing.py` (what needs no model call), `catalog_lists.py` (list questions answered from the catalog), `assistant.py` (`ask()`: the model's answer), `catalog_context.py` (what the model gets from the catalog), `model_client.py` (the provider call, queue and retries), `answer_text.py` (the text shown in the chat), `safety.py` (prompt-injection and company-data checks) |
| `ai_tool_hub/language/` | Czech text matching: `text_matching.py` (words, lemmas, tool names), `question_matching.py` (example questions, keyword phrases, small talk) |
| `ai_tool_hub/storage.py` | The database: schema, reset of an earlier schema, and every query (SQLite or PostgreSQL) |
| `ai_tool_hub/constants.py` | Catalog fields, categories and stored values (license models, statuses, frequencies) |
| `ai_tool_hub/catalog_review.py` | Standalone command-line catalog review, not used by the scheduled task |
| `ai_tool_hub/access.py`, `privacy.py`, `notifications.py`, `activity.py` | Accounts and roles, masking of personal data, email, the readable activity log |
| `ai_tool_hub/data_files.py` | Reading the files in `ai_tool_hub/data/` |
| `ai_tool_hub/data/` | Texts that are not code: `catalog/` (the sample catalog), `prompts/` (the model's instructions), `questions/` (example questions answered without the model), `vocabulary/` (synonyms, tool names and their forms, field labels) |
| `tests/` | Automated tests |
| `.streamlit/config.toml` | Theme color and hiding error details from users (they go to the server log) |

Each module starts with a description of what it does. Each page is a function that takes a `Context` (database, signed-in account, current catalog, the applicant's licenses and requests). Pages read and write the database only through `Store` methods. To change the schema, append a migration to `MIGRATIONS` in `storage.py`.

## Run locally

In a Python 3.11 or later virtual environment, run:

```sh
python -m pip install -r requirements.txt
python -m streamlit run app.py
```

By default, the app stores local data in SQLite (`hub.db`). On first startup, it creates the tables and populates the catalog with 75 sample entries.

A new database gets the schema and the sample catalog from `base-2`, and the later migrations in `MIGRATIONS` (`storage.py`) run once each, in one transaction, one app process at a time.

## Configuration

Set the following values through environment variables or Streamlit secrets. The defaults target GroqCloud.

| Setting | Description |
| --- | --- |
| `DATABASE_URL` | PostgreSQL connection string for persistent storage. The database role needs permission to create tables. |
| `MODEL_API_KEY` | Provider API key for chat responses. |
| `MODEL_BASE_URL` | Chat Completions API base URL. Default: `https://api.groq.com/openai/v1`. |
| `MODEL_ID` | Model identifier with JSON mode support. Default: `openai/gpt-oss-120b`. Groq's GPT-OSS 20B and 120B use strict structured outputs. |
| `MODEL_DAILY_LIMIT_PER_USER` | Model calls per account per UTC day (default 50). Answers from fixed patterns don't count; the administrator is exempt. |
| `MODEL_CONCURRENCY` | Model calls the app makes at the same time; the others wait in a queue. Default: `1`, because on Groq's free plan one question uses most of the per-minute token limit. |
| `MODEL_QUEUE_SECONDS` | How long a question may wait for its turn and for the provider's per-minute limit before the user gets "try again in a moment". Default: `120`. A refusal for the provider's daily limit is reported at once. |
| `MODEL_REASONING_EFFORT` | How much GPT-OSS on Groq reasons before answering: `low`, `medium` or `high`; empty = the provider's default. Default: `medium`. Choose `low` to reduce reasoning token usage. Ignored for other models and providers. |

E-mail addresses, phone and card numbers, Czech account and birth numbers, IBANs and API keys are masked before a question is stored, emailed or sent to the model provider. Names are not detected.

Prompt injection is handled in layers, as defense in depth next to the prompt. Some checks are enforced by the app: only the catalog's websites become links, images and HTML are never rendered, and they are removed with other links from the question before the model call and from its answer. Other checks match a finite list of phrases in `ai_tool_hub/data/questions/safety_phrases.tsv`, so they cover common wordings, not every one. Requests for the hidden instructions or to ignore the rules are declined without a model call. In a model answer, a sentence that states a company license, either way, is replaced by the catalog's value, and claims that a request was approved are removed. Questions whether company or personal data may go into a tool are answered by the app: it states the company license and the catalog's notes on data and says that permission depends on the company's data rules, never that data may be uploaded. None of this makes arbitrary model text immune to instructions in untrusted input.

## Deployment

In Streamlit Community Cloud, select the `marketaspinkova/ai-tool-hub` repository, the `main` branch, and `app.py` as the entry point. Configure the PostgreSQL connection and model credentials in the app’s secrets before deployment.

## Automated tests

Run `python -m unittest -v` from the repository root; the tests are in `tests/`. They cover storage, routing, masking, the model call (with a simulated response), email, and the pages through Streamlit's AppTest. The storage tests run on SQLite and, when configured, PostgreSQL. To also run the PostgreSQL checks, set `TEST_DATABASE_URL` to an empty, disposable database; they drop and recreate its `public` schema. GitHub Actions runs both against a PostgreSQL 16 service.

## Access and permissions

Run `python access.py` locally to generate five random credentials. Save the passwords privately. Append the generated `[login_hashes]` TOML section to Streamlit secrets. Put top-level settings such as `DATABASE_URL` before any TOML sections. Sign-in is required; missing credentials leave the application locked. Changing a hash invalidates that account's existing session. Avoid regenerating credentials unless rotating access.

| Account | Access |
| --- | --- |
| applicant1 / applicant2 | Submit requests, which go to manager1 / manager2 respectively, and view their own requests and questions. |
| manager1 / manager2 | Edit the catalog and decide the requests of their applicant. |
| admin | Edit the catalog and decide any pending request. Inspect all activity, unanswered questions and feedback. The administrator does not submit requests. |

The applicant-to-manager assignment is `MANAGER_OF` in `ai_tool_hub/access.py`. The app enables row-level security on application tables. Use a server-side database role that owns the application tables. Keep all database credentials in the hosting environment.

## Owner email alerts

For an SMTP service that supports implicit TLS, append an `[email]` section in Streamlit secrets with `host`, `port` (default 465), `username`, `password`, `sender`, `recipient`, and the deployed HTTPS `app_url`. Email contains the event type, UTC time and an authenticated link. The owner is emailed about chat questions, new requests (with the justification) and decisions (with the comment). Chat alerts include the full question and the reply shown in chat, with line breaks and the same sensitive-data masking used in activity logs. If the request fails, the alert includes a short failure notice. The activity view records delivery as sent, failed or disabled. Without SMTP configuration, submissions are still saved. Failed notifications are recorded without automatic retries.

To also email managers about new requests and applicants about decisions, add an `[email.accounts]` table that maps account names to addresses, for example `manager1 = "manager1@example.org"`. Accounts without an address get only the in-app notice.

## Chat routing and feedback

Some questions are answered without the model, from the files in `ai_tool_hub/data/questions/`:

- `small_talk.tsv`: greetings and their fixed replies. Compared without case, diacritics and
  final punctuation, but not by lemma, because the person matters: "jak se jmenuješ" is not
  "jak se jmenuje".
- `access_requests.tsv`: requests for a license ("Chci licenci na {tool}", "Chci {tool}"), which
  open the request dialogue.
- `license_questions.tsv`: questions about a tool's company license ("Máme {tool}?").
- `list_questions.tsv`: catalog-wide lists ("Které nástroje na {category} jsou placené?"),
  answered completely from the live catalog.

These three files have one format: a kind, then its example questions, separated by tabs.
`{tool}` is a tool's name, other name or listed form; `{category}` is a catalog category or a
run of its words. A question fits an example when its words are the same, compared twice: by
Czech lemmas (licenci = licence), and word by word, so text typed without diacritics fits too.
`question_synonyms.tsv` lists words that count as the same in examples (přístup = licenci,
k = pro = na), and `filler_words.tsv` words that are left out (prosím). Lemmas also join
grammatical persons, so "Chce licenci" counts as a request like "Chci licenci". A question with
extra constraints, negative wording or an omitted scope such as "A které jsou zdarma?" goes to
the model with the chat history, as does everything else. When an answer asks which tool an
ambiguous name means ("Máme Copilot?") and the reply only picks one ("GitHub"), the app asks the
earlier question again about that tool ("Máme GitHub Copilot?"). When the reply to a recommendation
only picks one of the recommended tools, as in `recommendation_picks.tsv` ("tak Canva"), the app answers with the reason it was
recommended, its license and the request button. A request that names no tool ("Chci licenci") is
for the tool the conversation is about: the tool of the latest answer about one tool (a pick), or
else the one tool named in the latest message that names any. A request may also name a tool by part of
its name ("Tak já chci GitHub") when the conversation offers it: a recommended tool, an option of the
last clarification, or the tool the conversation is about. Answers marked as not helpful are recorded for quality evaluation.

When the whole catalog is too large for one request, the model gets an index of every tool
(name, category, license model, company license), plus full details for the tools most relevant
to the question: tools it names, tools named earlier in the conversation, and tools whose category
or description matches its less common words. `question_words.tsv` lists the phrases that make a
question a recommendation, or ask for all details, tips or limits.

The files in `ai_tool_hub/data/vocabulary/` are meant to be edited without touching code; changes
take effect after a restart (on Streamlit Cloud, a push):

- `tool_synonyms.tsv`: other names for catalog tools and the Czech forms people write (Codexu,
  Canvou), one tool per line, catalog name first. A name listed for several tools, such as plain
  `Copilot`, is ambiguous: unless the question or conversation makes the tool clear, the chatbot
  asks which one is meant and offers the tools in the order of their lines. Model names (Opus,
  Neon, GPT-6) are listed under the provider's assistant, so "Máme Opus?" means Claude; the
  descriptions of the assistants name their models from the most capable down.
- `keyword_synonyms.tsv`: words that mean the same when choosing tools, one keyword per line,
  keyword first (`prezentace<TAB>slidy<TAB>snímky`). Inflected forms (obrázky, obrázků) come from
  the Czech dictionary, so the file lists only synonyms and forms the dictionary misses.
- `row_labels.tsv`: field labels the model may use when it pastes catalog rows into an answer.

The model's instructions are in `ai_tool_hub/data/prompts/`. Lines starting with `#` are
comments. The tests check that every tool name exists in the sample catalog, that no other name
is another tool's catalog name, and that no word belongs to two keywords.

Answers are not rated one by one, so rating does not interrupt the conversation. A button at the top
right of the chat, "Nevyřešeno, odeslat dotaz", records the latest answer as not helpful and
sends the user's message to the configured owner and, for an applicant, to their manager. The message is stored with the original activity and sent in a separate
plain-text email with a link to the event. The manager or the administrator answers it on "Ke zpracování"; the user gets an email
and sees the answer in "Moje dotazy". The user sees one confirmation whatever happens to the email;
the message and its delivery status are in Administrace.

## Nightly catalog review

A scheduled task in Codex in the cloud, signed in with the owner's ChatGPT account, reviews the catalog every night, so no computer has to stay on (a company deployment would use a company account). The task works directly with the app's Supabase database, with read-only queries:

1. It reads the public catalog fields, the open catalog gaps (aggregated) and the chat activity of the last 24 hours, for internal analysis. The company license is internal and is not checked.
2. It verifies selected public facts (description, license model, list price, tips, limits, official website) against official sources, including facts the questions showed missing.
3. It posts its findings and numbered proposals, each with a reason and sources, in ChatGPT for a person to approve.

The task does not change the catalog, log its runs in the app or send email. Approved proposals reach the database through a pull request, as described in [Approved review changes](#approved-review-changes); the migration records the review's report in Administrace when it applies them.

`ai_tool_hub/catalog_review.py` is an older standalone command-line version of the review that saves validated changes directly. The scheduled task does not use it.

### Approved review changes

A change a person approves after a review is not written to the live database by hand. It is added to the repository and saved on the next deployment:

1. `ai_tool_hub/data/catalog/approved/<date>.json` lists the changes: tool, field, the value before and after, the reason and https sources (`2026-11-29.json`, `2026-11-30.json`).
2. A migration `catalog-review-<date>` built with `_approved_review("<date>.json")` is appended to `MIGRATIONS` in `storage.py`.
3. The sample catalog (`catalog_seed.json`) gets the new values, so a new database starts with them.

The migration saves a change only while the field still has its value from before the review; a field edited in the app meanwhile is kept and reported as skipped. It records the review's report in the activity view only when it saved something, so a new database gets no report. A test runs for every file in `approved/`: it fails when a file has no migration, a change has no https source or an invalid value, or the sample catalog differs from the latest approved values, so a new review needs no test of its own.

## Sample catalog

The catalog includes AI applications, model families, AI features within broader
platforms, developer frameworks, and local runtimes (`ai_tool_hub/data/catalog/catalog_seed.json`).
The company has licenses for the tools with `"company_license": "Ano"` and none for the
others. `price` holds list prices from November 2026, shown to managers only. Descriptions
and tips avoid prices; limits may name a free-plan quota that a review confirmed with a source.

Categories are a fixed list in `ai_tool_hub/constants.py`; editors choose from it, and the
database accepts no other category, license model or company license value. Further categories
are stored in one text field (`other_categories`, separated by "; " in catalog order); the sample
ones are in `data/catalog/other_categories.tsv`, added by the `other-categories` migration to tools
that have none yet, which also renamed "Jazykové modely a lokální provoz" to "Jazykové modely".
