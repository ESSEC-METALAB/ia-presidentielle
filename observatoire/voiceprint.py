"""Whose voice is this: speaker embeddings compared with reference recordings.

Speaker separation (``transcribe.listen``) yields anonymous voices 0, 1, 2. This
module says which of them, if any, is a given candidate, by comparing each
voice with a **reference**: the candidate's own speech, chosen by an editor
and listed under ``voice:`` in ``sources.yaml``.

**No model names anyone.** The embedding model turns audio into a vector and
nothing more. The name comes from the editor's choice of reference
recordings; the decision is a cosine comparison against fixed thresholds. That
keeps the rule that the model never reports provenance.

**The reference vectors are never committed.** A voiceprint is biometric data
(RGPD art. 9) and the repository is public. They are rebuilt on the machine
that runs the video stage from two things that *are* committed: the reference
URLs and windows in ``sources.yaml``, and the embedding model pinned by hash.
Same inputs, same vectors, so the build is reproducible without publishing it.

Measured 2026-12-07 (``experiments/speaker_id``) on 7 candidates:
held-out speeches identified 7/7, chunk EER 0.2%, against 23.5% for the
wespeaker resnet34 previously used for clustering. Interview thresholds below
are **provisional** until ``gold/voiceprint_labels.csv`` is labelled by ear.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

import numpy as np

SAMPLE_RATE = 16_000

# Provisional, from title-expected interviews (2026-12-07): every corroborated
# match scored ≥ 0.72, every doubtful one 0.65–0.67. Re-pick from the ear
# labels with scripts/score_voiceprint_labels.py before trusting them.
MATCH_SCORE = 0.70   # cosine, voice centroid vs reference
MATCH_AGREE = 0.80   # share of the voice's chunks whose nearest reference is this person
MIN_VOICE_S = 15.0   # less talk time than this is not enough to say anything

# A person's reference windows must sound like one person (catches a window
# that holds the warm-up act), and two people's references must not sound
# alike (catches the same recording listed twice). Held-out speeches scored
# 0.81 at worst against their own reference and 0.49 at best against others.
REFERENCE_CONSISTENCY = 0.70
REFERENCE_MIN_S = 60.0

CHUNK_S, MIN_CHUNK_S = 8.0, 1.5


def unit(v: np.ndarray) -> np.ndarray:
    return v / np.linalg.norm(v, axis=-1, keepdims=True)


# --- matching ------------------------------------------------------------------

@dataclass(frozen=True)
class Voice:
    """One anonymous voice of a recording: its talk time and chunk embeddings."""
    speaker: int
    seconds: float
    chunks: np.ndarray  # (n, dim), unit rows

    @property
    def centroid(self) -> np.ndarray:
        return unit(self.chunks.mean(0))


@dataclass(frozen=True)
class Verdict:
    speaker: int
    seconds: float
    score: float   # cosine with the person's reference
    agree: float   # share of chunks nearest to the person's reference
    nearest: str   # whose reference the voice is closest to

    @property
    def is_match(self) -> bool:
        return (self.score >= MATCH_SCORE and self.agree >= MATCH_AGREE
                and self.seconds >= MIN_VOICE_S)


def judge(voices: list[Voice], refs: dict[str, np.ndarray], person: str) -> list[Verdict]:
    """Every voice, scored against ``person``'s reference. ``refs`` must hold
    every reference, not just this person's: agreement asks whether each chunk
    is nearer this person than anyone else, which is what stops a voice that is
    vaguely close to everyone from passing."""
    if person not in refs:
        raise KeyError(f"no voice reference for {person}")
    people = list(refs)
    R = np.stack([refs[p] for p in people])
    i = people.index(person)
    out = []
    for v in voices:
        cs = R @ v.centroid
        out.append(Verdict(speaker=v.speaker, seconds=v.seconds, score=float(cs[i]),
                           agree=float(((v.chunks @ R.T).argmax(1) == i).mean()),
                           nearest=people[int(cs.argmax())]))
    return out


def voices_of(person: str, voices: list[Voice], refs: dict[str, np.ndarray]) -> set[int]:
    """The anonymous speakers that are ``person``. Empty is the expected answer."""
    return {v.speaker for v in judge(voices, refs, person) if v.is_match and v.nearest == person}


# --- references ------------------------------------------------------------------

_TIME = re.compile(r"^(?:(\d+):)?(\d{1,2}):(\d{2})$")


def seconds(text: str | int) -> int:
    """``"1:02:03"``, ``"12:30"`` or a number of seconds."""
    if isinstance(text, int):
        return text
    m = _TIME.match(str(text).strip())
    if not m:
        raise ValueError(f"not a time: {text!r} (expected h:mm:ss or mm:ss)")
    h, mi, s = (int(g or 0) for g in m.groups())
    return h * 3600 + mi * 60 + s


@dataclass(frozen=True)
class Window:
    person: str
    url: str
    start: int
    end: int


def windows(people: list[dict]) -> list[Window]:
    """The ``voice:`` entries of ``sources.yaml``, validated."""
    out = []
    for p in people:
        for v in p.get("voice", []):
            w = Window(p["slug"], v["url"], seconds(v["from"]), seconds(v["to"]))
            if w.end - w.start < REFERENCE_MIN_S:
                raise ValueError(f"{p['slug']}: window {v['from']}-{v['to']} is shorter "
                                 f"than {REFERENCE_MIN_S:.0f} s")
            out.append(w)
    return out


def fingerprint(ws: list[Window], model_name: str) -> str:
    """What the reference vectors are a function of. A change to either the
    listed windows or the model rebuilds them."""
    spec = json.dumps([model_name, sorted((w.person, w.url, w.start, w.end) for w in ws)])
    return hashlib.sha256(spec.encode()).hexdigest()[:16]


@dataclass
class ReferenceReport:
    seconds: dict[str, float]
    consistency: dict[str, float]   # worst agreement between a person's own windows
    closest_other: dict[str, tuple[str, float]]
    problems: list[str]

    def summary(self) -> str:
        lines = [f"{p:22} {self.seconds[p]:6.0f} s  own-consistency {self.consistency[p]:.2f}  "
                 f"closest other {self.closest_other[p][0]} {self.closest_other[p][1]:.2f}"
                 for p in self.seconds]
        return "\n".join(lines + [f"PROBLEM {x}" for x in self.problems])


def check(per_window: dict[Window, Voice], refs: dict[str, np.ndarray]) -> ReferenceReport:
    secs: dict[str, float] = {}
    cons: dict[str, float] = {}
    problems: list[str] = []
    for p in refs:
        mine = [v for w, v in per_window.items() if w.person == p]
        secs[p] = sum(v.seconds for v in mine)
        cs = [float(a.centroid @ b.centroid) for i, a in enumerate(mine) for b in mine[i + 1:]]
        cons[p] = min(cs) if cs else 1.0
        if cons[p] < REFERENCE_CONSISTENCY:
            problems.append(f"{p}: reference windows do not sound like one person "
                            f"({cons[p]:.2f} < {REFERENCE_CONSISTENCY})")
        if len(mine) < 2:
            problems.append(f"{p}: one reference window cannot be checked against another")
    people = list(refs)
    near: dict[str, tuple[str, float]] = {}
    for p in people:
        others = [(q, float(refs[p] @ refs[q])) for q in people if q != p]
        near[p] = max(others, key=lambda x: x[1]) if others else ("-", 0.0)
        if near[p][1] >= MATCH_SCORE:
            problems.append(f"{p}: reference sounds like {near[p][0]} ({near[p][1]:.2f})")
    return ReferenceReport(secs, cons, near, problems)


def build(people: list[dict], listen_voices, audio,
          ) -> tuple[dict[str, np.ndarray], ReferenceReport]:
    """Reference vector per person with ``voice:`` entries.

    ``audio(url, start, end)`` gives a window's samples;
    ``listen_voices(samples) -> list[Voice]`` separates and embeds it;
    the window's longest-talking voice is taken to be the person, then checked
    against the person's other windows.
    """
    ws = windows(people)
    per_window: dict[Window, Voice] = {}
    for w in ws:
        voices = listen_voices(audio(w.url, w.start, w.end))
        if not voices:
            raise RuntimeError(f"{w.person}: no speech in {w.url} {w.start}-{w.end}")
        per_window[w] = max(voices, key=lambda v: v.seconds)
    refs = {}
    for p in dict.fromkeys(w.person for w in ws):
        chunks = np.concatenate([v.chunks for w, v in per_window.items() if w.person == p])
        refs[p] = unit(chunks.mean(0))
    report = check(per_window, refs)
    for p in refs:
        if report.seconds[p] < REFERENCE_MIN_S:
            report.problems.append(f"{p}: only {report.seconds[p]:.0f} s of reference speech")
    return refs, report


def save(path: Path, refs: dict[str, np.ndarray], fp: str) -> None:
    """Owner-only: biometric data, on a machine other accounts may share."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp.npz")
    np.savez(tmp, fingerprint=fp, people=np.array(list(refs)),
             vectors=np.stack(list(refs.values())))
    tmp.chmod(0o600)
    tmp.rename(path)


def load(path: Path, fp: str) -> dict[str, np.ndarray] | None:
    """The saved references, or ``None`` if absent or built from other inputs."""
    if not path.exists():
        return None
    z = np.load(path)
    if str(z["fingerprint"]) != fp:
        return None
    return dict(zip([str(p) for p in z["people"]], z["vectors"], strict=True))
