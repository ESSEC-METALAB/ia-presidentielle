"""Use case: read every source on candidacies, keep what each says, resolve the roster.

Run each morning before the register is built. A source that cannot be read is logged
and skipped: what it said before stays stored, and stays current, since its latest
successful reading is what `current` compares against.
"""

from collections.abc import Sequence
from dataclasses import dataclass

import structlog

from observatoire.domain.errors import SourceUnavailableError
from observatoire.domain.models import Candidate
from observatoire.domain.ports import CandidacySignals, Clock, ObservationStore
from observatoire.domain.roster import (
    EDITORIAL_SOURCE,
    CandidacyState,
    Confidence,
    StoredObservation,
    editorial_observation,
    mark_current,
    resolve,
)

_log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class RosterReading:
    states: tuple[CandidacyState, ...]
    new_observations: int
    failed_sources: tuple[str, ...]
    # People an outside source lists as running, absent from our roster.
    unlisted: tuple[StoredObservation, ...]


class TrackRoster:
    def __init__(
        self,
        *,
        signals: Sequence[CandidacySignals],
        store: ObservationStore,
        clock: Clock,
    ) -> None:
        self._signals = tuple(signals)
        self._store = store
        self._clock = clock

    def run(self, candidates: Sequence[Candidate], *, alert_from: Confidence) -> RosterReading:
        new, failed = self._read(candidates)
        return resolve_all(self._store, candidates, alert_from=alert_from, new=new, failed=failed)

    def _read(self, candidates: Sequence[Candidate]) -> tuple[int, tuple[str, ...]]:
        now = self._clock.now()
        editorial = [o for c in candidates if (o := editorial_observation(c)) is not None]
        new = self._store.record_observations(editorial, now)
        failed: list[str] = []
        for source in self._signals:
            try:
                observations = source.observe(candidates)
            except SourceUnavailableError as error:
                _log.warning("roster_source_failed", source_id=source.source_id, error=str(error))
                failed.append(source.source_id)
                continue
            added = self._store.record_observations(observations, now)
            _log.info(
                "roster_source_read", source_id=source.source_id, seen=len(observations), new=added
            )
            new += added
        return new, tuple(failed)


def resolve_all(
    store: ObservationStore,
    candidates: Sequence[Candidate],
    *,
    alert_from: Confidence,
    new: int = 0,
    failed: tuple[str, ...] = (),
) -> RosterReading:
    """From what is stored only: the register reads this without touching the network."""
    stored = mark_current(store.list_observations())
    ids = {c.id for c in candidates}
    states = tuple(
        resolve(
            person,
            [o for o in stored if o.observation.candidate_id == person.id],
            alert_from=alert_from,
        )
        for person in candidates
    )
    unlisted = tuple(
        o
        for o in stored
        if o.current
        and o.observation.candidate_id not in ids
        and o.observation.source_id != EDITORIAL_SOURCE
        and o.observation.status.value in ("declared", "designated")
        and not _withdrawn_later(o, stored)
    )
    return RosterReading(
        states=states, new_observations=new, failed_sources=failed, unlisted=unlisted
    )


def _withdrawn_later(item: StoredObservation, stored: Sequence[StoredObservation]) -> bool:
    seen = item.observation
    return any(
        o.current
        and o.observation.source_id == seen.source_id
        and o.observation.name == seen.name
        and o.observation.status.value == "withdrawn"
        for o in stored
    )
