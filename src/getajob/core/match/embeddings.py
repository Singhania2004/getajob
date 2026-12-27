"""Text similarity with a small local model. Optional: everything works without it."""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Callable

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from getajob.config import Settings
from getajob.core.jobs.models import Embedding, Job
from getajob.core.profile.schema import Profile
from getajob.core.search.schema import JobSearch

log = logging.getLogger("getajob.embeddings")

MODEL = "BAAI/bge-small-en-v1.5"
Embedder = Callable[[list[str]], list[np.ndarray]]


def job_text(job: Job) -> str:
    return f"{job.title}\n{(job.description or '')[:2000]}"


def candidate_text(profile: Profile | None, search: JobSearch) -> str:
    lines = [", ".join(search.roles), search.request]
    if profile:
        lines.append(", ".join(s.name for s in profile.skills))
        lines += [b.text for e in profile.experience for b in e.bullets]
        lines += [p.summary or p.name for p in profile.projects]
    return "\n".join(lines)[:3000]


def _key(text: str) -> str:
    return hashlib.sha256(f"{MODEL}\n{text}".encode()).hexdigest()


def _local_model(settings: Settings) -> Embedder:
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    from fastembed import TextEmbedding

    model = TextEmbedding(MODEL, cache_dir=str(settings.data_dir / "models"))
    return lambda texts: list(model.embed(texts))


def _load(session: Session, keys: set[str]) -> dict[str, np.ndarray]:
    found: dict[str, np.ndarray] = {}
    ordered = sorted(keys)
    for i in range(0, len(ordered), 500):
        rows = session.scalars(select(Embedding).where(Embedding.key.in_(ordered[i : i + 500])))
        found |= {r.key: np.frombuffer(r.vector, dtype=np.float32) for r in rows}
    return found


def update_embeddings(
    settings: Settings, session: Session, texts: list[str], embedder: Embedder | None = None
) -> int:
    """Embed the texts that have no stored vector yet."""
    wanted = {_key(t): t for t in texts}
    missing = [k for k in wanted if k not in _load(session, set(wanted))]
    if not missing:
        return 0
    try:
        vectors = (embedder or _local_model(settings))([wanted[k] for k in missing])
    except Exception as exc:  # e.g. offline before the first model download
        log.warning("Text similarity unavailable: %s", exc)
        return 0
    for key, vector in zip(missing, vectors, strict=True):
        unit = np.asarray(vector, dtype=np.float32)
        unit = unit / (np.linalg.norm(unit) or 1)
        session.merge(Embedding(key=key, vector=unit.astype(np.float32).tobytes()))
    session.commit()
    return len(missing)


def similarities(session: Session, reference: str, jobs: list[Job]) -> dict[int, float]:
    """Job id -> 0..1, spread over the jobs compared. Empty if vectors are missing."""
    keys = {j.id: _key(job_text(j)) for j in jobs}
    vectors = _load(session, {_key(reference), *keys.values()})
    base = vectors.get(_key(reference))
    if base is None:
        return {}
    raw = {i: float(base @ vectors[k]) for i, k in keys.items() if k in vectors}
    if len(raw) < 2:
        return {}
    # This model puts all texts between roughly 0.5 and 0.9, so only relative values mean much.
    low, high = min(raw.values()), max(raw.values())
    return {i: (v - low) / ((high - low) or 1) for i, v in raw.items()}
