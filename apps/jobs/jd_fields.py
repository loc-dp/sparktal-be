"""Clean JD fields from Claude so every value fits the Create new job form."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date, time
from typing import Any

from django.utils import timezone

from apps.candidates.cv_fields import VIETNAMESE_NAMED
from apps.companies.models import Location
from apps.jobs.functions import guess_function
from apps.jobs.models import (
    INTERVIEW_ROUNDS_MAX,
    INTERVIEW_ROUNDS_MIN,
    WORKING_HOURS_NOTE_MAX_LENGTH,
    JobFunction,
    Language,
    PayBasis,
    RoleType,
    WorkingHours,
    WorkModel,
)

MAX_TITLE_LENGTH = 120
MAX_WHY_LENGTH = 1500
# Company forms list 50+ duties once KPI goals are counted; the form takes them all.
MAX_ITEMS = 60
MAX_ITEM_LENGTH = 600
MAX_SKILLS = 20
MAX_SKILL_LENGTH = 40
MAX_PLACE_LENGTH = 80
# A monthly salary below 1 million VND is a figure in millions Claude did not expand ("15").
MIN_MONTHLY_VND = 1_000_000
MAX_MONTHLY_VND = 10_000_000_000
VND_SPELLINGS = {"vnd", "vnđ", "₫", "đ", "dong", "đồng"}
# A yearly figure becomes a monthly one rounded to 100,000 VND, the way people quote it.
MONTHLY_ROUNDING = 100_000
LIST_FIELDS = (
    "roles",
    "qualifications",
    "nice_to_have",
    "core_competencies",
    "benefits",
    "allowances",
    "reporting_line",
    "probation_expectations",
    "interview_process_details",
)
# Bullets, check marks and numbering ("1.", "2)", "a.") that a JD puts before an item.
BULLET = re.compile(r"^(?:[•●○◦▪▫■□►▸✓✔➢➤\-–—*+·]|(?:\d{1,2}|[a-zA-Z])[.)](?=\s))\s*")
# Layout leftovers at the end of an item: a list separator ("Lập kế hoạch;"), dots after
# its full stop ("theo qui định. …."), a space before its full stop ("nhân viên .").
TRAILING = re.compile(r"\s*[;,]+$|(?<=\.)\s+[.…]+$|\s+(?=[.…]+$)")
CLOCK = re.compile(r"(?P<hour>\d{1,2}):(?P<minute>\d{2})(?::\d{2})?")
SENTENCE_BREAK = re.compile(r"[.!?;:\n]+")
# Telling the JD's own language: share of words with a Vietnamese letter, or of English
# function words. On the 30 test JDs, Vietnamese ones score 0.37 or more, English ones 0.01
# or less with 0.14 or more function words; mixed ones fall in between and add nothing.
WORD = re.compile(r"[^\W\d_]+")
VIETNAMESE_LETTERS = frozenset("ăâđêôơưạảấầẩẫậắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹ")
ENGLISH_FUNCTION_WORDS = frozenset(
    ("the", "and", "of", "to", "with", "for", "in", "a", "is", "are", "on", "will", "be")
)
MIN_LANGUAGE_WORDS = 40
VIETNAMESE_SHARE = 0.3
STRAY_VIETNAMESE_SHARE = 0.05
ENGLISH_SHARE = 0.1


@dataclass(frozen=True)
class OfficeRef:
    id: str
    city: str
    place: str = ""


def _squeeze(value: Any) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def _capped(value: Any, limit: int) -> str:
    """Squeezed onto one line and cut at a word boundary."""
    text = _squeeze(value)
    if len(text) <= limit:
        return text
    return text[: limit + 1].rsplit(" ", 1)[0]


def _paragraphs(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    lines = (_squeeze(line) for line in value.splitlines())
    return "\n".join(line for line in lines if line)[:MAX_WHY_LENGTH].strip()


def _items(value: Any) -> list[str]:
    """One clean item per line, bullets stripped, repeats dropped (ignoring case)."""
    if not isinstance(value, list):
        return []
    items: list[str] = []
    seen: set[str] = set()
    for entry in value:
        if not isinstance(entry, str):
            continue
        for line in entry.splitlines():
            item = TRAILING.sub("", BULLET.sub("", _squeeze(line), count=1).strip())
            item = item[:MAX_ITEM_LENGTH]
            if item and item.lower() not in seen:
                items.append(item)
                seen.add(item.lower())
    return items[:MAX_ITEMS]


def _without(items: list[str], *others: list[str]) -> list[str]:
    taken = {item.lower() for other in others for item in other}
    return [item for item in items if item.lower() not in taken]


def _lists(raw: dict[str, Any]) -> dict[str, list[str]]:
    """Each item in one field only: the narrower field keeps it."""
    lists = {field: _items(raw.get(field)) for field in LIST_FIELDS}
    lists["qualifications"] = _without(
        lists["qualifications"], lists["nice_to_have"], lists["core_competencies"]
    )
    lists["benefits"] = _without(lists["benefits"], lists["allowances"])
    return lists


def _letters(text: str) -> str:
    """Letters and digits only: what is left of the JD's words once Claude repairs a layout."""
    return "".join(ch for ch in unicodedata.normalize("NFC", text).casefold() if ch.isalnum())


def _found(text: str, page: str) -> bool:
    """Whether every sentence of text is in page (a source already run through _letters)."""
    parts = [part for part in (_letters(part) for part in SENTENCE_BREAK.split(text)) if part]
    return bool(parts) and all(part in page for part in parts)


def _drafted(why: str, claimed: Any, roles: list[str], source: str) -> bool:
    """Whether the form should warn that Claude wrote why_we_need_you.

    Claude's own flag is unreliable both ways: it flags a paragraph it copied and passes a
    reworded one as copied. The JD's text decides instead, once most duties are found in it:
    a PDF's text layer can differ from the pages Claude read.
    """
    if not why:
        return False
    page = _letters(source)
    readable = bool(roles) and 2 * sum(_found(role, page) for role in roles) >= len(roles)
    if not readable:
        return claimed is True
    return not _found(why, page)


def _amount(value: Any, yearly: bool) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if yearly:
        value = round(value / 12 / MONTHLY_ROUNDING) * MONTHLY_ROUNDING
    return value if MIN_MONTHLY_VND <= value <= MAX_MONTHLY_VND else None


def _salary(value: Any) -> tuple[int | None, int | None]:
    """A monthly or yearly VND range fills the form, as monthly; USD or odd figures stay blank."""
    if not isinstance(value, dict):
        return None, None
    currency = _squeeze(value.get("currency")).lower()
    if currency not in VND_SPELLINGS or value.get("period") not in ("month", "year", None):
        return None, None
    yearly = value.get("period") == "year"
    low, high = _amount(value.get("minimum"), yearly), _amount(value.get("maximum"), yearly)
    if value.get("minimum") is not None and low is None:
        return None, None
    if value.get("maximum") is not None and high is None:
        return None, None
    if low is not None and high is not None and high < low:
        return None, None
    return low, high


def _choice(value: Any, choices: list[str]) -> str:
    return value if isinstance(value, str) and value in choices else ""


def _same_place(office: str, place: Any) -> bool:
    """Whether a JD's place is an office's: "Shibuya, Tokyo" is in "Tokyo, Japan", and so is
    "Japan"."""
    if not isinstance(place, str) or not place.strip():
        return False
    office_city, jd_city = office.casefold(), place.casefold()
    return office_city.split(",")[0].strip() in jd_city or (
        jd_city.split(",")[-1].strip() in office_city
    )


def _office(city: Any, place: Any, work_model: str, offices: list[OfficeRef]) -> str:
    """The company's only office in that city; no guess when there are none or several.
    Offices abroad share one code, so there the JD's place has to name the office's."""
    if work_model == WorkModel.REMOTE or city == Location.OTHER:
        return ""
    matches = [office for office in offices if office.city == city]
    if city == Location.ABROAD:
        matches = [office for office in matches if _same_place(office.place, place)]
    return matches[0].id if len(matches) == 1 else ""


def _city(city: Any, place: Any, work_model: str, office: str) -> str:
    """Where the JD puts the job when no office could be picked for it, so the form can ask
    to check: the city's label, or the place as written when it has no code."""
    if office or work_model == WorkModel.REMOTE:
        return ""
    if city in Location.values and city not in (Location.OTHER, Location.ABROAD):
        return Location(city).label
    return _capped(place, MAX_PLACE_LENGTH)


def _written_in(source: str) -> str:
    """The language a JD is written in, by the share of its words: "vi", "en" or "" when
    mixed, short or another language."""
    words = WORD.findall(unicodedata.normalize("NFC", source).casefold())
    if len(words) < MIN_LANGUAGE_WORDS:
        return ""
    vietnamese = sum(1 for word in words if VIETNAMESE_LETTERS.intersection(word)) / len(words)
    if vietnamese >= VIETNAMESE_SHARE:
        return Language.VIETNAMESE.value
    english = sum(1 for word in words if word in ENGLISH_FUNCTION_WORDS) / len(words)
    if vietnamese < STRAY_VIETNAMESE_SHARE and english >= ENGLISH_SHARE:
        return Language.ENGLISH.value
    return ""


def _names_vietnamese(source: str) -> bool:
    page = "".join(unicodedata.normalize("NFC", source).casefold().split())
    return any(name in page for name in VIETNAMESE_NAMED)


def _languages(value: Any, source: str) -> list[str]:
    """The codes Claude gave, plus the language the JD itself is written in.

    The prompt counts a Vietnamese JD as asking for Vietnamese. Haiku often leaves an English
    JD's language out, and adds Vietnamese to an English JD that never names it; the eval's
    adjudication counted both as misses.
    """
    codes = [code for code in value if code in Language.values] if isinstance(value, list) else []
    own = _written_in(source)
    if own == Language.ENGLISH and not _names_vietnamese(source):
        codes = [code for code in codes if code != Language.VIETNAMESE]
    return list(dict.fromkeys([*codes, own] if own else codes))


def _flag(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _rounds(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if INTERVIEW_ROUNDS_MIN <= value <= INTERVIEW_ROUNDS_MAX else None


def _start_date(value: Any) -> str:
    """A start date still ahead; an old JD's date has passed and would only mislead."""
    try:
        start = date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return ""
    return start.isoformat() if start and start >= timezone.localdate() else ""


def _skills(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    skills: list[str] = []
    seen: set[str] = set()
    for item in value:
        skill = _squeeze(item).strip(" .-")
        if skill and len(skill) <= MAX_SKILL_LENGTH and skill.lower() not in seen:
            skills.append(skill)
            seen.add(skill.lower())
    return skills[:MAX_SKILLS]


def _clock(value: Any) -> time | None:
    """A time of day written "H:MM" or "HH:MM", seconds allowed; anything else is None."""
    match = CLOCK.fullmatch(value.strip()) if isinstance(value, str) else None
    if match is None:
        return None
    try:
        return time(int(match["hour"]), int(match["minute"]))
    except ValueError:
        return None


def _working_hours(raw: dict[str, Any]) -> dict[str, Any]:
    """The type, and with it either its times or Other's note, as the job form takes them
    (spec 2026-12-06 §3). Times come only as a pair that ends after it starts; Other with
    nothing to say is no answer."""
    work_type = _choice(raw.get("working_hours"), WorkingHours.values)
    # `_capped` keeps one character over when there is no space to cut at.
    note = _capped(raw.get("working_hours_note"), WORKING_HOURS_NOTE_MAX_LENGTH)
    note = note[:WORKING_HOURS_NOTE_MAX_LENGTH].strip()
    start, end = _clock(raw.get("work_start")), _clock(raw.get("work_end"))
    if work_type == WorkingHours.OTHER and not note:
        work_type = ""
    if not work_type or work_type == WorkingHours.OTHER or not (start and end and start < end):
        start = end = None
    return {
        "working_hours": work_type,
        "work_start": start.strftime("%H:%M") if start else None,
        "work_end": end.strftime("%H:%M") if end else None,
        "working_hours_note": note if work_type == WorkingHours.OTHER else "",
    }


def normalize_jd(raw: dict[str, Any], offices: list[OfficeRef], source: str = "") -> dict[str, Any]:
    """Return the full JD field contract, dropping any value that would not fit.

    `source` is the JD's text, used to check what Claude says it copied. Bounty, the note for
    recruiters and the company's own search (internal candidate, how long it has looked) are
    never part of it: no JD says them. Function falls back to the server's guess.
    """
    if raw.get("is_job_description") is False:
        raw = {}
    why = _paragraphs(raw.get("why_we_need_you"))
    lists = _lists(raw)
    drafted = _drafted(why, raw.get("why_we_need_you_drafted"), lists["roles"], source)
    work_model = _choice(raw.get("work_model"), WorkModel.values)
    salary_min, salary_max = _salary(raw.get("salary"))
    office = _office(raw.get("city"), raw.get("location"), work_model, offices)
    title = _capped(raw.get("title"), MAX_TITLE_LENGTH)
    skills = _skills(raw.get("skills"))
    return {
        "title": title,
        "function": _choice(raw.get("function"), JobFunction.values)
        or (guess_function(title, skills) if title else ""),
        "why_we_need_you": why,
        "why_we_need_you_drafted": drafted,
        **{field: "\n".join(items) for field, items in lists.items()},
        "salary_min": salary_min,
        "salary_max": salary_max,
        "pay_basis": _choice(raw.get("pay_basis"), PayBasis.values),
        "work_model": work_model,
        "office": office,
        "unmatched_city": _city(raw.get("city"), raw.get("location"), work_model, office),
        "skills": skills,
        **_working_hours(raw),
        "role_type": _choice(raw.get("role_type"), RoleType.values),
        "languages": _languages(raw.get("languages"), source if raw else ""),
        "salary_negotiable": _flag(raw.get("salary_negotiable")),
        "interview_rounds_count": _rounds(raw.get("interview_rounds_count")),
        "target_start_date": _start_date(raw.get("target_start_date")),
    }


def has_content(fields: dict[str, Any]) -> bool:
    """Whether a read found anything that looks like a job: a title or its duties."""
    return bool(fields["title"] or fields["roles"] or fields["qualifications"])
