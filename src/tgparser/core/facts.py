"""What is read out of every post stage 2 lets through, checked by the code.

Stage 2 is asked once per post for the facts users are matched on: the
section, the niches, the pay, the country and currency, and for a vacancy its
company, format and place. `read` keeps what the model wrote only where it is
one of the values the code knows, and works out the rest itself — the pay in
US dollars to filter on, with the small table of rates below and no network,
since a model is no good at sums and the filter needs one number to compare.

What `read` returns is written into the order's payload, and is what the
matching compares against each user's settings, with no model asked:

  section      "order" | "vacancy"
  niches       {niche key: [sub-niche key, ...]}, catalog keys only
               (core/niches.py); [] when the sub-niche could not be told.
               Never {} on a post stage 2 lets through: an answer naming no
               niche of the catalog is not taken (llm._verdict)
  budget       str | None — the pay as written: an order's budget, a
               vacancy's salary
  budget_usd   int | None — that pay in US dollars, for a month of it when
               it is a rate (see `PER_MONTH`); None when no amount or no known
               currency is named
  budget_per   "project" | "hour" | "day" | "week" | "month" | "year" | None
  currency     str | None — ISO 4217 code of the pay
  country      str | None — ISO 3166 alpha-2 code of the client or the job
  work_format  "remote" | "office" | "hybrid" | None — vacancies only
  location     str | None — vacancies only, as written
  company      str | None — vacancies only
"""

import re

from . import niches as catalog

SECTIONS = ("order", "vacancy")
WORK_FORMATS = ("remote", "office", "hybrid")

# US dollars for one unit of each currency: approximate, and fixed on purpose.
# The budget filter is a handful of thresholds ($50, $100, $300, $1000), and a
# rate a tenth off moves an order across one of them about as often as the
# client's own rounding does. Refresh by hand when a currency drifts by more.
RATES: dict[str, float] = {
    "USD": 1.0, "EUR": 1.08, "GBP": 1.27, "CHF": 1.13, "CAD": 0.73, "AUD": 0.66,
    "RUB": 0.011, "BYN": 0.30, "UAH": 0.024, "KZT": 0.002, "UZS": 0.00008,
    "KGS": 0.0115, "TJS": 0.092, "AZN": 0.59, "GEL": 0.37, "AMD": 0.0026,
    "MDL": 0.056, "PLN": 0.25, "CZK": 0.043, "TRY": 0.029, "AED": 0.27,
    "ILS": 0.27, "INR": 0.012, "CNY": 0.14, "SEK": 0.095, "NOK": 0.093,
    "BRL": 0.18, "PKR": 0.0036, "BDT": 0.0082, "NGN": 0.00065, "PHP": 0.017,
    "IDR": 0.000061, "VND": 0.000038, "EGP": 0.020,
}
# How many of a rate's units a month holds. A rate is read as a month of it:
# "300$/month" is $300, "$40/hour" is $6 400, a salary of "$120k/year" is
# $10 000 — what such work pays for a month, which is the one number an order
# paid by the hour and one paid by the project can both be held against.
PER_MONTH = {"project": 1.0, "hour": 160.0, "day": 21.0, "week": 4.33, "month": 1.0,
             "year": 1 / 12}

# Currency as a model or a post writes it, each pattern before any it
# contains: Belarusian rubles before rubles, "R$", "C$", "A$" and "US$"
# before "$", "E£" before "£".
_CURRENCY_MARKS: tuple[tuple[str, str], ...] = (
    ("BRL", r"\br\$|\bbrl\b"),
    ("EGP", r"\be£|\begp\b"),
    ("BYN", r"\bbyn\b|\bbyr\b|бел\.?\s*р(?:уб|\.)|белорусск\w* рубл"),
    # Canada's and Australia's dollars, as their posts write them.
    ("CAD", r"\bca?\$|\bcad\b|канадск\w* доллар\w*"),
    ("AUD", r"\bau?\$|\baud\b|австралийск\w* доллар\w*"),
    ("USD", r"us\$|\busdt?\b|\$|доллар\w*|\bбакс\w*|\bdollars?\b"),
    ("EUR", r"€|\beur\b|\beuros?\b|евро\b"),
    ("GBP", r"£|\bgbp\b|фунт\w*"),
    ("UAH", r"₴|\buah\b|грн\b|гривн\w*|гривен"),
    ("KZT", r"₸|\bkzt\b|тенге|(?<=\d)\s?тг\b"),
    ("UZS", r"\buzs\b|\bсум\b|\bсумов\b"),
    # Not "рубеж", as in "за рубежом".
    ("RUB", r"₽|\brub(?:les?)?\b|\brur\b|руб(?:л\w*|\.|\b)|(?<=\d)\s?р\.|"
            r"(?<=\d)\s?т\.?\s?р\b"),
    ("PLN", r"\bpln\b|zł|злот\w*"),
    ("GEL", r"₾|\bлари\b"),
    ("AMD", r"֏|\bдрам\w*"),
    ("TRY", r"₺|\bлир[аы]?\b"),
    ("INR", r"₹|\binr\b|\bрупи\w*"),
)
_CURRENCY = re.compile("|".join(f"(?P<{code}>{rx})" for code, rx in _CURRENCY_MARKS),
                       re.IGNORECASE)
_CODE = re.compile(r"[A-Z]{3}")
_CODE_ALIASES = {"RUR": "RUB", "USDT": "USD", "BYR": "BYN"}

# A figure: "50 000", "1,500", "€1.500" (a dot before three digits groups
# thousands), "12.50", "2,5к"; then a word that multiplies it.
_NUMBER = re.compile(
    r"(?<![\d.,])(\d{1,3}(?:[   '.,]\d{3})+(?![\d])|\d+)([.,]\d+)?"
    r"\s?(k\b|к\b|тыс\w*\.?|т(?=\.?\s?р)|млн\w*|mln\b|m\b(?!\w))?",
    re.IGNORECASE)
# What joins the two ends of a range: "750–1500", "от 100 до 150", "20 to 30",
# "$100 - $200": a dash or a word, and a symbol or a space either side.
_RANGE = re.compile(r"\W{0,3}(?:-|–|—|до|to)\W{0,3}", re.IGNORECASE)
# What a rate is paid per, by the word nearest the start: "$40/hour", "120 000
# ₽ в месяц", "€80k per year". A sum with none of them is for the project; a
# salary with none is a month's, which reads the same (PER_MONTH).
_PER: tuple[tuple[str, re.Pattern], ...] = tuple(
    (per, re.compile(rx, re.IGNORECASE)) for per, rx in (
        ("hour", r"/\s?(?:h|hr|hour|ч|час)\b|\bper hour\b|\ban hour\b|\bhourly\b|\bв час\b|"
                 r"\bза час\b|\bпочасов"),
        ("day", r"/\s?(?:d|day|день|дн)\b|\bper day\b|\ba day\b|\bday rate\b|\bв день\b|"
                r"\bв сутки\b"),
        ("week", r"/\s?(?:w|wk|week|нед)\w*|\bper week\b|\ba week\b|\bweekly\b|\bв неделю\b"),
        ("month", r"/\s?(?:mo|mon|month|мес)\w*|\bper month\b|\ba month\b|\bmonthly\b|"
                  r"\bв месяц\b|\bежемесячн\w*|\bмес\b"),
        ("year", r"/\s?(?:y|yr|year|год)\b|\bper year\b|\ba year\b|\bannual\w*|\byearly\b|"
                 r"\bв год\b|\bгодов\w*"),
    ))
_MULTIPLIER = {"k": 1e3, "к": 1e3, "т": 1e3, "тыс": 1e3, "млн": 1e6, "mln": 1e6, "m": 1e6}

# Countries as a model writes them instead of the code it was asked for.
_COUNTRY_ALIASES = {
    "RUS": "RU", "RUSSIA": "RU", "РОССИЯ": "RU", "РФ": "RU",
    "BLR": "BY", "BELARUS": "BY", "БЕЛАРУСЬ": "BY", "РБ": "BY",
    "UKR": "UA", "UKRAINE": "UA", "УКРАИНА": "UA",
    "KAZ": "KZ", "KAZAKHSTAN": "KZ", "КАЗАХСТАН": "KZ",
    "UZB": "UZ", "UZBEKISTAN": "UZ", "УЗБЕКИСТАН": "UZ",
    "USA": "US", "США": "US", "UNITED STATES": "US",
    "UK": "GB", "GBR": "GB", "UNITED KINGDOM": "GB", "GREAT BRITAIN": "GB",
    "DEU": "DE", "GERMANY": "DE", "ГЕРМАНИЯ": "DE",
}
_WORK_FORMATS = {
    "remote": "remote", "удалённо": "remote", "удаленно": "remote", "удалёнка": "remote",
    "удаленка": "remote", "office": "office", "onsite": "office", "on-site": "office",
    "on site": "office", "in-office": "office", "офис": "office", "hybrid": "hybrid",
    "гибрид": "hybrid",
}
# A company or a place longer than this is a sentence the model put in the
# wrong key, not a name.
_NAME_MAX = 100


def section(payload: dict) -> str:
    """The section of an order however old: an order stored before sections
    were read says it only by its tier."""
    found = payload.get("section")
    if found in SECTIONS:
        return found
    return "vacancy" if payload.get("tier") == "v" else "order"


def currency_of(text: object) -> str | None:
    """The currency a budget as written is in, by its first mark, or None."""
    found = _CURRENCY.search(str(text or ""))
    return found.lastgroup if found else None


def _figure(match: re.Match) -> float:
    whole, fraction, multiplier = match.group(1), match.group(2), match.group(3)
    value = float(re.sub(r"\D", "", whole) + (("." + fraction[1:]) if fraction else ""))
    if multiplier:
        word = multiplier.lower().rstrip(".")
        value *= next((m for w, m in _MULTIPLIER.items() if word.startswith(w)), 1)
    return value


def amount_of(text: object) -> float | None:
    """The figure a budget as written names: the first one, or the top of the
    first range ("$750–1500" is 1500, "до 50к" 50 000). The top, because the
    filter asks whether a post could pay what a user wants: a client who says
    "up to 1500" would. None when there is no figure."""
    text = str(text or "")
    numbers = list(_NUMBER.finditer(text))
    if not numbers:
        return None
    top = _figure(numbers[0])
    for before, after in zip(numbers, numbers[1:], strict=False):
        if not _RANGE.fullmatch(text[before.end():after.start()]):
            break
        top = max(top, _figure(after))
    return top


def per_of(text: object) -> str | None:
    """What a budget as written is paid per; "project" for a sum with no rate,
    None for no budget at all."""
    text = str(text or "")
    if not text.strip():
        return None
    found = [(m.start(), per) for per, pattern in _PER if (m := pattern.search(text))]
    return min(found)[1] if found else "project"


def to_usd(amount: float | None, currency: str | None, per: str | None) -> int | None:
    """A month of pay in whole US dollars, or None when it cannot be told."""
    rate = RATES.get(currency or "")
    if amount is None or rate is None:
        return None
    return round(amount * rate * PER_MONTH.get(per or "project", 1.0))


def _currency(answer: dict, budget: str | None) -> str | None:
    if found := currency_of(budget):
        return found
    raw = answer.get("currency")
    if isinstance(raw, list):
        raw = next((x for x in raw if isinstance(x, str)), None)
    if not isinstance(raw, str):
        return None
    code = raw.strip().upper()
    code = _CODE_ALIASES.get(code, code)
    if _CODE.fullmatch(code):
        return code
    return currency_of(raw)


def country_code(raw: object) -> str | None:
    """An ISO 3166-1 alpha-2 code, from a code or a name as a model or an
    admin writes it ("US", "usa", "США"); the first one of a list; None for
    anything else."""
    for one in raw if isinstance(raw, list) else [raw]:
        if not isinstance(one, str):
            continue
        code = one.strip().upper()
        code = _COUNTRY_ALIASES.get(code, code)
        if re.fullmatch(r"[A-Z]{2}", code):
            return code
    return None


def _name(raw: object) -> str | None:
    if not isinstance(raw, str | int | float) or isinstance(raw, bool):
        return None
    text = " ".join(str(raw).split())
    return text if text and len(text) <= _NAME_MAX and text.lower() != "null" else None


def read(answer: dict) -> dict:
    """The facts of one stage-2 answer, every one of them checked: a value the
    code does not know becomes None (or {} for the niches), never an error,
    since a fact that could not be read must not cost the post its card."""
    budget = answer.get("budget")
    budget = " ".join(str(budget).split()) if isinstance(budget, str | int | float) \
        and not isinstance(budget, bool) and str(budget).strip() else None
    currency = _currency(answer, budget)
    per = per_of(budget)
    facts = {
        "section": answer.get("section") if answer.get("section") in SECTIONS else "order",
        "niches": catalog.clean(answer.get("niches")),
        "budget": budget,
        "budget_usd": to_usd(amount_of(budget), currency, per),
        "budget_per": per if amount_of(budget) is not None else None,
        "currency": currency,
        "country": country_code(answer.get("country")),
        "work_format": None, "location": None, "company": None,
    }
    if facts["section"] == "vacancy":
        work_format = str(answer.get("work_format") or "").strip().lower()
        facts["work_format"] = _WORK_FORMATS.get(work_format)
        facts["location"] = _name(answer.get("location"))
        facts["company"] = _name(answer.get("company"))
    return facts
