"""Settle disagreements between sources with one fixed rule.

Claude reports what each source says; this code decides, so the outcome is predictable:
1. the user's own statement wins, then the primary source (the resume by default);
2. if neither says anything, a disputed optional detail is left out;
3. a required field (a name or title) cannot be left out, so the next source in order is used.
"""

from __future__ import annotations

from typing import Any

from getajob.core.profile.grounding import contains_term, normalize
from getajob.core.profile.schema import Conflict, ConflictOption, Evidence, Item, Profile

_ORDER = ("user", "resume", "portfolio", "github")


def _report(conflict: Conflict) -> dict[str, Any]:
    return conflict.model_dump(exclude={"decision"})


def _pick(conflict: Conflict, primary: str, required: bool) -> ConflictOption | None:
    ranked = sorted(
        (o for o in conflict.options if o.value),
        key=lambda o: (o.source != "user", o.source != primary, _ORDER.index(o.source)),
    )
    if not ranked:
        return None
    return ranked[0] if required or ranked[0].source in ("user", primary) else None


def _apply(item: Item, conflict: Conflict, primary: str) -> None:
    field = conflict.field
    required = field != "links" and type(item).model_fields[field].is_required()
    winner = _pick(conflict, primary, required)
    if field == "links":
        disputed = {normalize(o.value) for o in conflict.options if o.value}
        kept = [x for x in item.links if normalize(x) not in disputed]
        item.links = [*kept, winner.value] if winner else kept
    else:
        setattr(item, field, winner.value if winner else None)
    if winner:
        evidence = Evidence(source=winner.source, quote=winner.quote)
        if evidence not in item.evidence:
            item.evidence.append(evidence)
        conflict.decision = f"used {winner.source}: {winner.value}"
    else:
        conflict.decision = "left out: sources disagree and neither you nor the "
        conflict.decision += f"{primary} settles it"


def _problems(item: Item, conflict: Conflict) -> list[str]:
    name = f"{type(item).__name__.lower()} conflict on {conflict.field!r}"
    if conflict.field not in type(item).model_fields:
        return [f"{name}: this item type has no such field."]
    if len({o.source for o in conflict.options}) < 2:
        return [f"{name}: needs options from at least two different sources."]
    if not any(o.value for o in conflict.options):
        return [f"{name}: at least one option needs a value."]
    return [
        f"{name}: {o.value!r} does not appear in its {o.source} quote."
        for o in conflict.options
        if o.value and not contains_term(o.value, normalize(o.quote))
    ]


def resolve_conflicts(profile: Profile, current: Profile | None, primary: str) -> list[str]:
    """Decide every newly reported conflict in place. Returns problems with the reports.

    A conflict already settled in ``current`` is not applied again, so a value the user has
    since corrected by hand is never overwritten.
    """
    settled = {i.id: i.conflicts for i in current.items()} if current else {}
    errors: list[str] = []
    for item in profile.items():
        for conflict in item.conflicts:
            old = [c for c in settled.get(item.id, []) if _report(c) == _report(conflict)]
            if old:
                conflict.decision = old[0].decision
            elif problems := _problems(item, conflict):
                errors += problems
            else:
                _apply(item, conflict, primary)
    return errors


def decisions(profile: Profile) -> list[dict[str, Any]]:
    return [
        {
            "item": item.id,
            "field": c.field,
            "decision": c.decision,
            "sources": {o.source: o.value or o.quote for o in c.options},
        }
        for item in profile.items()
        for c in item.conflicts
    ]
