"""Decide which gaps in a search are worth a question.

A fixed questionnaire asks things the user has already said; pure free text misses
dealbreakers. So the user speaks freely, and only what is still missing is asked for.
"""

from __future__ import annotations

from typing import Any

from getajob.core.search.schema import JobSearch

# These change which jobs are fetched at all, so a wrong guess wastes the whole search.
_ESSENTIAL: list[tuple[tuple[str, ...], str]] = [
    (("employment_types",), "What kind of work: internship, full-time, contract, ...?"),
    (
        ("locations", "work_modes"),
        "Where can you work: which cities or countries, and remote, hybrid or on-site?",
    ),
    (("seniority",), "What level should the jobs be aimed at?"),
]

# These only improve ranking. Offered once, together, and easy to skip.
_OPTIONAL = {
    "salary": "minimum pay",
    "exclude_keywords": "dealbreakers",
    "exclude_companies": "companies to avoid",
    "companies": "companies you'd love",
    "industries": "industries",
    "skills": "skills you want to use",
    "start": "when you can start",
    "work_authorization": "visa or work-permit needs",
}


def review(search: JobSearch) -> dict[str, Any]:
    """What to ask next. ``ready`` means the search can run without guessing."""
    ask = [
        {"fields": missing, "question": question}
        for fields, question in _ESSENTIAL
        if (missing := [f for f in fields if getattr(search, f) is None])
    ]
    assumed = {
        name: value.model_dump(mode="json", exclude={"basis", "strength"}, exclude_none=True)
        for name in JobSearch.model_fields
        if getattr(value := getattr(search, name), "basis", None) == "assumed"
    }
    return {
        "ready": not ask,
        "ask_now": ask,
        "confirm": assumed,
        "optional": [label for f, label in _OPTIONAL.items() if not getattr(search, f)],
    }
