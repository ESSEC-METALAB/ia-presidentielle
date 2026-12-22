"""Where each person stands in the race, over time, from sources of unequal confidence.

The register publishes one status per person. That status is the editor's record
(config/candidates.yaml), unless an official list says otherwise. Every other source is
an *observation*: stored with the day it was first and last seen, never overwritten, so
the history of who said what about a candidacy, and when, survives any later change,
including a source quietly dropping what it said.

An observation that contradicts the published status raises an *alert*. The site shows
alerts from sources at or above a configured confidence, labelled as unverified, until
an editor updates the record; lower ones go to the editors' note only.
"""

import re
import unicodedata
from collections.abc import Iterable, Sequence
from datetime import date
from enum import IntEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from observatoire.domain.models import Candidacy, CandidacyStatus, Candidate

EDITORIAL_SOURCE = "editorial"


class Confidence(IntEnum):
    """How much a source's word on a candidacy weighs. Higher is stronger."""

    PATTERN = 1  # a phrase matched in a text: a lead, never shown on the site
    PRESS = 2  # a press report
    AGGREGATOR = 3  # a community list that cites a source for each entry (MieuxVoter)
    PARTY = 4  # the party's own communiqué
    OWN_WORDS = 5  # the person's own statement, read by a person
    EDITORIAL = 6  # the editors' record, config/candidates.yaml
    OFFICIAL = 7  # the Conseil constitutionnel's list: overrides the editorial record


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class CandidacyObservation(_Frozen):
    """One source saying one thing about one person's candidacy."""

    candidate_id: str | None  # None: a person who is not in our roster
    name: str
    status: CandidacyStatus
    effective_on: date | None  # the day of the declaration or withdrawal, as stated
    source_id: str
    source_url: str
    confidence: Confidence
    evidence: str | None = None  # the words or the row that carry it, short

    @property
    def key(self) -> str:
        """Same source, person, status and day: the same observation seen again."""
        day = self.effective_on.isoformat() if self.effective_on else "-"
        who = self.candidate_id or name_key(self.name)
        return f"{self.source_id}|{who}|{self.status.value}|{day}|{self.source_url}"


class StoredObservation(_Frozen):
    observation: CandidacyObservation
    first_seen_at: AwareDatetime
    last_seen_at: AwareDatetime
    # Still said by its source at that source's latest successful reading.
    current: bool = True


class CandidacyState(_Frozen):
    """What the register shows for one person, and why."""

    candidate_id: str
    published: Candidacy | None
    published_by: str  # EDITORIAL_SOURCE, or an official source's id
    alert: StoredObservation | None = None  # strongest contradiction shown on the site
    leads: tuple[StoredObservation, ...] = ()  # contradictions below the site threshold
    history: tuple[StoredObservation, ...] = Field(default_factory=tuple)


def name_key(name: str) -> str:
    """Accents, case and punctuation aside: "Édouard Philippe" == "edouard philippe"."""
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return " ".join(re.sub(r"[^a-z ]", " ", plain.casefold()).split())


def match_candidate(name: str, candidates: Sequence[Candidate]) -> str | None:
    """Full name or a configured alias, whole: an outside list gives full names."""
    wanted = name_key(name)
    for person in candidates:
        if wanted in {name_key(n) for n in (person.name, *person.aliases)}:
            return person.id
    return None


def is_running(status: CandidacyStatus | None) -> bool:
    return status in (CandidacyStatus.DECLARED, CandidacyStatus.DESIGNATED)


def editorial_observation(person: Candidate) -> CandidacyObservation | None:
    """The editors' record, stored like any other source so its changes have a history."""
    record = person.candidacy
    if record is None:
        return None
    return CandidacyObservation(
        candidate_id=person.id,
        name=person.name,
        status=record.status,
        effective_on=record.since,
        source_id=EDITORIAL_SOURCE,
        source_url=record.sources[0],
        confidence=Confidence.EDITORIAL,
        evidence=record.note,
    )


def mark_current(observations: Iterable[StoredObservation]) -> list[StoredObservation]:
    """An observation is current when its source still said it at its latest reading."""
    stored = list(observations)
    latest: dict[str, AwareDatetime] = {}
    for item in stored:
        source = item.observation.source_id
        if source not in latest or item.last_seen_at > latest[source]:
            latest[source] = item.last_seen_at
    return [
        item.model_copy(update={"current": item.last_seen_at >= latest[item.observation.source_id]})
        for item in stored
    ]


def resolve(
    person: Candidate,
    observations: Sequence[StoredObservation],
    *,
    alert_from: Confidence,
) -> CandidacyState:
    """`observations`: this person's, already through `mark_current`."""
    history = tuple(sorted(observations, key=_chronology))
    published, published_by = _published(person.candidacy, history)
    contradictions = sorted(
        (o for o in history if _contradicts(o, published)),
        key=lambda o: (o.observation.confidence, _chronology(o)),
        reverse=True,
    )
    shown = [o for o in contradictions if o.observation.confidence >= alert_from]
    return CandidacyState(
        candidate_id=person.id,
        published=published,
        published_by=published_by,
        alert=shown[0] if shown else None,
        leads=tuple(o for o in contradictions if o.observation.confidence < alert_from),
        history=history,
    )


def _chronology(item: StoredObservation) -> tuple[date, AwareDatetime]:
    day = item.observation.effective_on or item.first_seen_at.date()
    return day, item.first_seen_at


def _published(
    editorial: Candidacy | None, history: Sequence[StoredObservation]
) -> tuple[Candidacy | None, str]:
    official = [o for o in history if o.current and o.observation.confidence is Confidence.OFFICIAL]
    if not official:
        return editorial, EDITORIAL_SOURCE
    latest = official[-1]
    record = Candidacy(
        status=latest.observation.status,
        since=latest.observation.effective_on,
        checked_on=latest.last_seen_at.date(),
        sources=(latest.observation.source_url,),
    )
    return record, latest.observation.source_id


def _contradicts(item: StoredObservation, published: Candidacy | None) -> bool:
    """Still said, not the editors' own record, on the other side of running/not running,
    and not older than the published record: an old declaration is not news after a
    withdrawal."""
    seen = item.observation
    if not item.current or seen.source_id == EDITORIAL_SOURCE:
        return False
    # No record counts as running, as `Candidate.is_running` has it.
    ours_running = published is None or is_running(published.status)
    if is_running(seen.status) == ours_running:
        return False
    since = published.since if published else None
    return since is None or seen.effective_on is None or seen.effective_on > since
