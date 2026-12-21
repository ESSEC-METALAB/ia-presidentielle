"""CandidacySignals over an outside list of candidacies (a RosterSource, e.g. MieuxVoter).

Each row gives up to two observations: the declaration and the withdrawal, each on its
own day, so the list's history of a person is kept even when it only shows the latest.
"""

from collections.abc import Iterator, Sequence

from observatoire.domain.models import CandidacyStatus, Candidate
from observatoire.domain.ports import RosterSource
from observatoire.domain.roster import CandidacyObservation, Confidence, match_candidate
from observatoire.domain.watch import RosterEntry


class RosterListSignals:
    def __init__(
        self, roster: RosterSource, *, source_id: str, url: str, confidence: Confidence
    ) -> None:
        self._roster = roster
        self._source_id = source_id
        self._url = url
        self._confidence = confidence

    @property
    def source_id(self) -> str:
        return self._source_id

    def observe(self, candidates: Sequence[Candidate]) -> list[CandidacyObservation]:
        """SourceUnavailableError from the list propagates: no reading, nothing current."""
        return [o for entry in self._roster.fetch() for o in self._entry(entry, candidates)]

    def _entry(
        self, entry: RosterEntry, candidates: Sequence[Candidate]
    ) -> Iterator[CandidacyObservation]:
        who = match_candidate(entry.name, candidates)
        for status, day in (
            (CandidacyStatus.DECLARED, entry.declared_on),
            (CandidacyStatus.WITHDRAWN, entry.withdrawn_on),
        ):
            if day is not None:
                yield CandidacyObservation(
                    candidate_id=who,
                    name=entry.name,
                    status=status,
                    effective_on=day,
                    source_id=self._source_id,
                    source_url=self._url,
                    confidence=self._confidence,
                    evidence=_row(entry),
                )


def _row(entry: RosterEntry) -> str:
    """The list's row, restated: what the observation rests on."""
    parts = [entry.name, entry.party or "parti non précisé"]
    parts.append(f"annonce {entry.declared_on or '—'}")
    parts.append(f"retrait {entry.withdrawn_on or '—'}")
    return ", ".join(parts)
