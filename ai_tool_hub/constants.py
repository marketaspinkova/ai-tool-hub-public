"""Catalog fields and the stored values shared by the database, the model call and the pages.

The values are Czech because they are stored in the database and shown as they are.
"""
from typing import NamedTuple

# Price is shown to managers and the administrator only; it informs their license decisions.
FIELDS = {
    "name": "Název", "category": "Kategorie", "other_categories": "Další kategorie", "description": "Popis",
    "pricing": "Licenční model", "company_license": "Firemní licence",
    "price": "Cena", "tips": "Tipy", "limits": "Omezení", "website": "Oficiální web",
}

# The most general category first, then alphabetically, so a category is easy to find among the tiles.
CATEGORIES = (
    "AI asistenti", "Datová analytika", "Hlas a hudba", "Jazykové modely", "Obrázky a design", "Prezentace",
    "Produktivita a automatizace", "Programování", "Psaní, marketing a překlad", "Rešerše a vyhledávání",
    "Video", "Vývoj AI aplikací",
)
# A tool has one category and may list others; they are stored in one text field, separated by this
# (category names contain commas).
CATEGORY_SEPARATOR = "; "


def other_categories(tool):
    """The tool's further categories, in catalog order, without its main category."""
    listed = {name.strip() for name in (tool.get("other_categories") or "").split(CATEGORY_SEPARATOR.strip())}
    return [category for category in CATEGORIES if category in listed and category != tool.get("category")]


def tool_categories(tool):
    """Every category the tool is in: its main category first."""
    return [tool["category"], *other_categories(tool)]

UNVERIFIED = "Neověřeno"

# An official website: https only, without spaces, quotes, angle brackets or parentheses,
# so it is safe as a Markdown link target.


def is_web_address(value, max_length=200, forbidden="\"'<>()[]"):
    """An https:// address without spaces or the `forbidden` characters, so it can be shown as a link."""
    rest = value[len("https://"):]
    return (value.startswith("https://") and 3 <= len(rest) <= max_length
            and not any(char.isspace() or char in forbidden for char in rest))

PAID_PLAN = "Placený tarif"
FREEMIUM = "Freemium"
FREE_PLAN = "Bezplatný"
PRICING_OPTIONS = (UNVERIFIED, PAID_PLAN, FREEMIUM, FREE_PLAN)
REQUESTABLE_PRICING = (PAID_PLAN, FREEMIUM)

LICENSE_AVAILABLE = "Ano"
LICENSE_UNAVAILABLE = "Ne"
LICENSE_OPTIONS = (LICENSE_UNAVAILABLE, LICENSE_AVAILABLE)

# What an applicant is told about a tool they already have, or already asked for; {} is the tool.
LICENSE_GRANTED = "Licenci na {} už máte přidělenou."
REQUEST_WAITING = "Vaše žádost o licenci na {} čeká na schválení."
SEE_MY_LICENSES = "Podrobnosti najdete v sekci Moje licence."

REQUEST_PENDING = "Čeká"
REQUEST_APPROVED = "Schváleno"
REQUEST_REJECTED = "Zamítnuto"

FREQUENCIES = ("Denně", "Několikrát týdně", "Několikrát měsíčně", "Příležitostně")

# Chat outcomes logged as unanswered questions (gaps) for the administrator.
GAP_OUTCOMES = ("missing", "outside", "unclear")


def is_known(value):
    """False for an empty or unverified catalog value."""
    return bool((value or "").strip()) and value.strip() != UNVERIFIED


def accepts_requests(tool):
    """Only paid plans can be requested, as the assignment specifies."""
    return tool["pricing"] in REQUESTABLE_PRICING


def has_company_license(tool):
    return tool["company_license"] == LICENSE_AVAILABLE


class RequestLabels(NamedTuple):
    button: str
    heading: str
    hint: str


def request_labels(tool):
    """Texts of a request: access under a company license, or buying a license."""
    if has_company_license(tool):
        return RequestLabels("Zažádat o licenci", "Žádost o licenci",
                             "Firma licenci má, stačí přidělit přístup.")
    return RequestLabels("Zažádat o nákup licence", "Žádost o nákup licence",
                         "Licence se musí nejdřív zakoupit.")


def license_rank(tool, own=frozenset()):
    """Sort key that puts tools the user can access, then tools with a company license, first."""
    return 0 if tool["id"] in own else 1 if has_company_license(tool) else 2


MANAGER_ONLY_FIELDS = ("price",)
