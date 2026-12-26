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
  only_from    [region key, ...] — the regions (REGIONS) the performer must
               live in, when the post makes that a condition of taking the
               work ("US only", "EU residents"); [] when anyone may take it,
               or it cannot be told. Where the performer lives, not where the
               client is (`country`), nor their citizenship: home_region is
               where a user lives, and a Russian in Belgrade is a Russian
               citizen all the same
  work_format  "remote" | "office" | "hybrid" | None — vacancies only
  location     str | None — vacancies only, as written
  company      str | None — vacancies only
"""

import re
from collections import Counter
from collections.abc import Iterable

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
    "U.S.": "US", "U.S.A.": "US", "AMERICA": "US", "UNITED STATES OF AMERICA": "US",
    "CANADA": "CA", "КАНАДА": "CA", "AUSTRALIA": "AU", "АВСТРАЛИЯ": "AU",
    "INDIA": "IN", "ИНДИЯ": "IN", "UKRAINE": "UA", "POLAND": "PL", "ПОЛЬША": "PL",
}
# What gives away the country of a Cyrillic post that names none: services only
# that country works with, its phone numbers and sites, its letters. The first
# that matches wins, so Belarus and Ukraine come before Russia: a client in
# Minsk mentions VK, one in Moscow never a ЕРИП. Ukrainian is told by two of
# its letters, one being as often a spammer's look-alike. Russian on its own is
# no sign at all: half of Ukraine's clients write in it. Nor are flags and
# "РФ": ads list countries they serve, and a post may be leaving Russia out.
_COUNTRY_SIGNS = tuple((code, re.compile(rx, re.IGNORECASE | re.DOTALL)) for code, rx in (
    ("BY", r"ў|(?<!\d)\+?375[\s(-]{0,2}\d{2}|\bтк рб\b|\bерип\b|\bkufar\b|\bкуфар\w*|"
           r"\bonliner\b|\bбел\.?\s?руб|\w\.by\b"),
    ("UA", r"[іїєґ].*[іїєґ]|\bшукаю\b|\bпотріб\w*|\bгрн\b|\bгривн\w*|₴|\bфоп\b|"
           r"(?<!\d)\+?38[\s(-]{0,2}0[\s(-]{0,2}\d{2}|"
           r"\bприват ?банк\w*|\bмон[оo]банк\w*|\bmonobank\b|\bнов(?:а|ая) (?:пошта|почта)\b|"
           r"\w\.ua\b"),
    ("RU", r"яндекс\w*|\byandex\w*|\bя\.\s?директ\w*|\bвконтакте\b|\bвк\b|\bvk\b|"
           r"\bавито\b|\bavito\b|\bwildberries\b|\bвайлдберр?из\w*|\bвб\b|\bwb\b|\bozon\b|"
           r"\bозон\b|\bсбер(?:банк\w{0,2})?\b|\bтинькоф+\w*|\bт-банк\w*|\bсамозанят\w*|"
           r"\bю-?(?:касс\w*|kassa|мани)\b|\brobokassa\b|\bробокасс\w*|\b2 ?гис\b|\brutube\b|"
           r"\bрутуб\w*|\bгосуслуг\w*|\bбитрикс\w*|\bbitrix\w*|\bamo ?crm\b|\bгеткурс\w*|"
           r"\bgetcourse\b|(?<!\d)(?:\+7|8)[\s(-]{0,2}9\d{2}[\s)-]{0,2}\d{3}|\w\.(?:ru|рф)\b"),
))
_CYRILLIC = re.compile(r"[а-яёіїєґў]", re.IGNORECASE)
# How many people have to give their country away before their feed is taken to
# be from one, and what share of them has to be from the same. Not higher: a
# Ukrainian post gives itself away far more often than a Russian one, so one
# Ukrainian in five in a Russian chat is fewer than that among the silent.
FEED_VOICES, FEED_SHARE = 5, 0.75
# Where a post may take its performers from, by region: a user says which one
# they live in (users.Settings.home_region), and a post that takes only other
# regions' is not theirs to take. Regions rather than countries: posts say "US
# only" and "EU residents" far more often than any other country, and nobody
# looks for theirs among two hundred. The USA and Canada are regions of their
# own, since that is how they are asked for. Russia's neighbours with Georgia
# are «СНГ», Ukraine and Moldova Europe, Turkey and Egypt the Middle East.
REGIONS = ("us", "ca", "eu", "cis", "asia", "mena", "latam", "africa", "oceania")
_REGION_COUNTRIES = {
    "us": "US PR GU VI AS MP UM",
    "ca": "CA",
    "eu": "AT BE BG HR CY CZ DK EE FI FR DE GR HU IE IT LV LT LU MT NL PL PT RO SK SI ES SE "
          "IS LI NO CH GB AD MC SM VA AL BA ME MK RS XK UA MD GI IM JE GG FO GL AX",
    "cis": "RU BY KZ UZ KG TJ TM AM AZ GE",
    "asia": "CN HK MO TW JP KR KP MN IN PK BD LK NP BT MV AF TH VN ID PH MY SG KH LA MM BN TL",
    "mena": "TR AE SA QA KW BH OM YE IQ IR IL PS JO LB SY EG",
    "latam": "MX GT BZ HN SV NI CR PA CU DO HT JM BS BB TT CO VE EC PE BO CL AR UY PY BR GY "
             "SR GF AG DM GD KN LC VC AW CW BQ SX MF BL KY TC VG AI MS GP MQ BM",
    "africa": "DZ AO BJ BW BF BI CV CM CF TD KM CG CD CI DJ GQ ER SZ ET GA GM GH GN GW KE LS "
              "LR LY MG MW ML MR MU MA MZ NA NE NG RW ST SN SC SL SO ZA SS SD TZ TG TN UG ZM "
              "ZW EH RE YT SH",
    "oceania": "AU NZ PG FJ SB VU NC PF WS TO KI TV NR PW FM MH CK NU TK WF NF",
}
_REGION_OF = {c: region for region, codes in _REGION_COUNTRIES.items() for c in codes.split()}
# A region as a post or a model names it, rather than a country's code. Each
# reads as widely as it is used: APAC takes in Australia, EMEA everything from
# Lisbon to Cape Town — a region read too narrowly would keep a post from
# somebody it was meant for, and a card is better than a lost order.
_REGION_ALIASES: dict[str, tuple[str, ...]] = {
    # The EU's own words are its members; "Europe" in a post takes in the
    # Caucasus and Turkey too, where much of this audience moved.
    **dict.fromkeys(("EU", "EEA", "EUROPEAN UNION", "SCHENGEN", "ЕС", "ЕВРОСОЮЗ"), ("eu",)),
    **dict.fromkeys(("EUROPE", "ЕВРОПА"), ("eu", "cis", "mena")),
    # «Только СНГ» is as often "Russian-speaking": Ukraine and the Baltics too.
    **dict.fromkeys(("CIS", "EAEU", "СНГ", "ЕАЭС"), ("cis", "eu")),
    # "Asia" takes in Central Asia, which a user there may call СНГ; the
    # parts of it named do not.
    **dict.fromkeys(("ASIA", "АЗИЯ"), ("asia", "cis")),
    **dict.fromkeys(("SOUTH ASIA", "SOUTHEAST ASIA", "EAST ASIA"), ("asia",)),
    **dict.fromkeys(("APAC", "ASIA PACIFIC", "ASIA-PACIFIC"), ("asia", "oceania")),
    **dict.fromkeys(("MIDDLE EAST", "GCC", "БЛИЖНИЙ ВОСТОК"), ("mena",)),
    **dict.fromkeys(("MENA",), ("mena", "africa")),
    **dict.fromkeys(("EMEA",), ("eu", "cis", "mena", "africa")),
    **dict.fromkeys(("LATAM", "LATIN AMERICA", "SOUTH AMERICA", "CENTRAL AMERICA",
                     "ЛАТАМ", "ЛАТИНСКАЯ АМЕРИКА"), ("latam",)),
    # Egypt is in the Middle East here, and Africa all the same.
    **dict.fromkeys(("AFRICA", "АФРИКА"), ("africa", "mena")),
    **dict.fromkeys(("OCEANIA", "ANZ", "ОКЕАНИЯ"), ("oceania",)),
    **dict.fromkeys(("NORTH AMERICA", "СЕВЕРНАЯ АМЕРИКА"), ("us", "ca", "latam")),
    # "America" is most often the USA and now and then the continent: read as
    # the continent, since a Canadian it was meant for losing it costs more
    # than a card too many to an Argentine. As a country it stays the USA.
    **dict.fromkeys(("AMERICAS", "AMERICA", "АМЕРИКА"), ("us", "ca", "latam")),
}
# What says that anyone may take the work: one of them anywhere in the list,
# and the post takes everyone.
_ANYWHERE = {"WORLDWIDE", "GLOBAL", "ANYWHERE", "INTERNATIONAL", "REMOTE", "ANY",
             "ВЕСЬ МИР", "ЛЮБАЯ", "ЛЮБОЙ", "ВСЕ"}
# What a model writes for "nothing" in a list it was told to leave empty.
# Namibia's and Norway's codes among them: a weak model's "NA" or "no" read
# as a country would keep the post from nearly everyone, and a post that
# really takes only Namibians reaches a few more people than it should.
_NOTHING = {"NA", "N/A", "NO", "NONE", "NULL", "NIL", "-", "НЕТ"}
# US time zones whose letters are countries' codes: "US hours (ET/PT)" read
# as Ethiopia and Portugal would keep the post from the Americans it is for.
# A list with one of them is anyone's, as a place the code cannot tell is.
_TIME_ZONES = {"ET", "PT", "MT"}
# Several places written as one string: "US/Canada", "EU, UK", "US or CA".
_LIST_SPLIT = re.compile(r"\s*(?:[/,;|&+]|\bor\b|\band\b|\bили\b)\s*", re.IGNORECASE)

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


def is_country(code: str) -> bool:
    """Whether `code` is a country's ISO code, one REGIONS places: "EU" and
    "XX" are two letters, and no country."""
    return code in _REGION_OF


def is_cyrillic(text: str) -> bool:
    return _CYRILLIC.search(text) is not None


def country_by_signs(text: str) -> str | None:
    """The country a Cyrillic post gives away without naming it, by
    `_COUNTRY_SIGNS`; None when nothing in it does, and for any other post."""
    if not is_cyrillic(text):
        return None
    return next((code for code, rx in _COUNTRY_SIGNS if rx.search(text)), None)


def country_of_feed(posts: Iterable[tuple[str, str, object]]) -> str | None:
    """The country a feed's Cyrillic posts come from, out of its posts, the
    oldest first: (who wrote it, the text, the country it names). "" when its
    people are from different ones, None while too few of them have said.

    People and not posts, each by the last country they gave: one ad posted
    daily is one voice. Only a country `country_by_signs` can tell is an
    answer, since any other is seen only where a post names it.
    """
    voices: dict[str, str] = {}
    for who, text, named in posts:
        if is_cyrillic(text) and (code := country_code(named) or country_by_signs(text)):
            voices[who] = code
    if len(voices) < FEED_VOICES:
        return None
    code, n = Counter(voices.values()).most_common(1)[0]
    known = {code for code, _ in _COUNTRY_SIGNS}
    return code if n >= FEED_SHARE * len(voices) and code in known else ""


def regions_of(raw: object) -> list[str]:
    """The regions a post takes performers from, in REGIONS' order, out of
    what the model wrote: countries' codes or names and regions' names, one
    or a list. [] — anyone may take it — for nothing, for a word that says
    anywhere, and for a list with anything in it the code cannot place: a
    region it cannot tell must not keep a post from anybody."""
    found: set[str] = set()
    words = []
    for one in raw if isinstance(raw, list) else [raw]:
        if not isinstance(one, str):
            continue
        whole = " ".join(one.replace("_", " ").split()).upper()
        # "N/A" whole before it is split into an N and an A.
        words += [whole] if whole in _NOTHING else _LIST_SPLIT.split(whole)
    for word in words:
        if not word or word in _NOTHING:
            continue
        if word in _ANYWHERE or word in _TIME_ZONES:
            return []
        # The words before the keys: "MENA" and "CIS" are keys too, and
        # read as the key alone they would leave out the Maghreb and Ukraine.
        if word in _REGION_ALIASES:
            found.update(_REGION_ALIASES[word])
        elif word.lower() in REGIONS:
            found.add(word.lower())
        elif (code := country_code(word)) and code in _REGION_OF:
            found.add(_REGION_OF[code])
        else:
            # One place it cannot tell, and the list is not known whole:
            # "Latin America and Spain" read as Latin America alone would
            # keep it from the Spaniards it was meant for.
            return []
    return [r for r in REGIONS if r in found]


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
        "only_from": regions_of(answer.get("only_from")),
        "work_format": None, "location": None, "company": None,
    }
    if facts["section"] == "vacancy":
        work_format = str(answer.get("work_format") or "").strip().lower()
        facts["work_format"] = _WORK_FORMATS.get(work_format)
        facts["location"] = _name(answer.get("location"))
        facts["company"] = _name(answer.get("company"))
    return facts
