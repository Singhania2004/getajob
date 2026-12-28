"""Check profile claims against the ingested source text.

What is enforced for every new or changed item:
- each evidence quote occurs in the named source;
- names, titles, dates and technologies occur in the item's own quotes;
- numbers and proper nouns in free text occur in the item's own quotes.

What is not: whether prose built only from ordinary words means the same as its quote
("helped with" vs "led"). That is why the user reviews the profile.
"""

from __future__ import annotations

import calendar
import html
import re
import unicodedata
from collections.abc import Iterable, Mapping

from getajob.core.profile.schema import Basics, Item, Profile

_SUPERSCRIPTS = str.maketrans({c: f"^{d}" for d, c in enumerate("⁰¹²³⁴⁵⁶⁷⁸⁹")})
_PUNCT = str.maketrans(
    {**dict.fromkeys("‐‑‒–—−", "-"), **dict.fromkeys("‘’", "'"), **dict.fromkeys("“”", '"')}
)
_INVISIBLE = re.compile("[\u200b-\u200f\u2060\ufeff\u00ad]")
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_MONTHS = set(calendar.month_name[1:])
_WORD = re.compile(r"(?<!\w)\w[\w.+#-]*")  # may start with a digit: "3D"


def _clean(text: str) -> str:
    text = html.unescape(text).translate(_SUPERSCRIPTS)
    text = _INVISIBLE.sub("", unicodedata.normalize("NFKC", text)).translate(_PUNCT)
    return " ".join(text.split())


def normalize(text: str) -> str:
    return _clean(text).casefold()


def contains_term(term: str, normalized_text: str) -> bool:
    """Whole-term match: 'C' is not found in 'C++', nor 'Java' in 'JavaScript'."""
    pattern = rf"(?<!\w){re.escape(normalize(term))}(?![\w#]|\+\+)"
    return re.search(pattern, normalized_text) is not None


def _numbers(text: str) -> set[str]:
    return {n.replace(",", "") for n in _NUMBER.findall(text)}


def _same_month(word: str, normalized_support: str) -> bool:
    """'September' is supported by 'Sep 2024'."""
    if word not in _MONTHS:
        return False
    short = word[:3].casefold()
    return any(contains_term(m, normalized_support) for m in (short, f"{short}t"))


def unsupported_tokens(text: str, normalized_support: str) -> list[str]:
    """Numbers and proper nouns in ``text`` that the supporting text does not contain."""
    text = _clean(text)
    missing = sorted(_numbers(text) - _numbers(normalized_support))
    for match in _WORD.finditer(text):
        word = match.group().rstrip(".-")
        if word == word.lower():
            continue
        before = text[: match.start()].rstrip()
        sentence_start = not before or before[-1] in ".!?:;"
        if sentence_start and word[1:] == word[1:].lower():
            continue  # ordinary capitalised first word
        if contains_term(word, normalized_support) or _same_month(word, normalized_support):
            continue
        for part in word.split("-"):  # "ResNet-based" is supported by "ResNet"
            is_name = part != part.lower()
            if is_name and part not in missing and not contains_term(part, normalized_support):
                missing.append(part)
    return missing


# Per item type: fields that must appear verbatim, and free-text fields.
_FACTS = ("name", "title", "company", "institution", "degree", "location", "start", "end")
_FACTS += ("score", "date")
_PROSE = ("text", "summary")


def _own_fields(item: Item) -> dict:
    return item.model_dump(exclude={"bullets"})


def _check_item(item: Item, label: str, sources: Mapping[str, str], corpus: str) -> list[str]:
    if not item.evidence:
        return [f"{label}: no evidence. Quote the source text that supports it."]
    errors = []
    for ev in [*item.evidence, *(o for c in item.conflicts for o in c.options)]:
        if ev.source == "user":
            continue
        if ev.source not in sources:
            errors.append(f"{label}: source '{ev.source}' has not been ingested.")
        elif normalize(ev.quote) not in sources[ev.source]:
            errors.append(f"{label}: quote not found in {ev.source}: {ev.quote!r}")
    if errors:
        return errors

    support = " \n ".join(normalize(ev.quote) for ev in item.evidence)
    facts = [(f, getattr(item, f, None)) for f in _FACTS]
    facts += [("tech", t) for t in getattr(item, "tech", [])]
    for field, value in facts:
        if value and not contains_term(value, support):
            errors.append(f"{label}: {field} {value!r} does not appear in its evidence quotes.")
    for field in _PROSE:
        if missing := unsupported_tokens(getattr(item, field, None) or "", support):
            errors.append(f"{label}: {field} mentions {missing}, absent from its evidence quotes.")
    errors += _check_links(getattr(item, "links", []), label, corpus + support)
    return errors


def _check_links(links: Iterable[str], label: str, corpus: str) -> list[str]:
    return [
        f"{label}: link not found in any source: {link}"
        for link in links
        if normalize(link).rstrip("/") not in corpus
    ]


def _check_basics(basics: Basics, current: Basics | None, corpus: str) -> list[str]:
    errors = []
    for field in ("name", "email", "phone", "location"):
        value = getattr(basics, field)
        if value and value != getattr(current, field, None) and not contains_term(value, corpus):
            errors.append(f"basics.{field}: {value!r} not found in any source.")
    for field in ("headline", "summary"):
        value = getattr(basics, field)
        if not value or value == getattr(current, field, None):
            continue
        if missing := unsupported_tokens(value, corpus):
            errors.append(f"basics.{field}: mentions {missing}, not found in any source.")
    known = set(current.links) if current else set()
    return errors + _check_links((x for x in basics.links if x not in known), "basics", corpus)


def _label(item: Item) -> str:
    text = getattr(item, "name", None) or getattr(item, "text", None)
    text = text or getattr(item, "company", None) or getattr(item, "institution", "")
    return f"{type(item).__name__.lower()} {text[:60]!r}"


def check_profile(
    profile: Profile, sources: Mapping[str, str], current: Profile | None = None
) -> list[str]:
    """Return every problem found (empty list = grounded).

    Items identical to ``current`` are accepted as they are: they were verified when saved,
    or the user wrote them into profile.yaml by hand, and the user is the authority.
    """
    normalized = {name: normalize(text) for name, text in sources.items()}
    corpus = " \n ".join(normalized.values())
    trusted = {i.id: _own_fields(i) for i in current.items()} if current else {}

    errors = _check_basics(profile.basics, current.basics if current else None, corpus)
    for item in profile.items():
        if item.id and trusted.get(item.id) == _own_fields(item):
            continue
        errors += _check_item(item, _label(item), normalized, corpus)
    return errors


def user_stated(profile: Profile) -> list[str]:
    """IDs of items that rest at least partly on what the user said, not on a document."""
    return [i.id for i in profile.items() if any(e.source == "user" for e in i.evidence)]
