"""Does the scorer give the same score twice? Re-scores a sample of published statements
and compares with the scores the site shows, without saving anything.

A score is a reading, not a measurement: if the same quote, sent again to the same
model with the same prompt, comes back a point or two away, averages and gaps of a
fraction of a point mean nothing. This puts a number on it before anyone reads one.

The second reading goes through the same review as the first (evidence must be in the
quote), so what is compared is what would have been published.
"""

import random
from collections.abc import Mapping, Sequence

from pydantic import BaseModel, ConfigDict

from observatoire.application.score_statements import ScoreStatements
from observatoire.domain.annotation import framing_key
from observatoire.domain.ports import Clock, Scorer
from observatoire.domain.register import RegisterEntry
from observatoire.domain.scoring import StatementScore


class ScaleAgreement(BaseModel):
    model_config = ConfigDict(frozen=True)

    compared: int  # statements scored on this scale both times
    exact: int
    within_one: int
    mean_gap: float  # mean absolute difference, in points
    only_once: int  # scored one time and not the other (no score, or evidence dropped)

    @property
    def exact_share(self) -> float:
        return self.exact / self.compared if self.compared else 0.0

    @property
    def within_one_share(self) -> float:
        return self.within_one / self.compared if self.compared else 0.0


class ConsistencyReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    scorer_version: str
    sampled: int
    failed: int  # no answer the second time
    scales: Mapping[str, ScaleAgreement]


class _Kept:
    """A score store that keeps nothing beyond this run."""

    def __init__(self) -> None:
        self.scores: dict[str, StatementScore] = {}

    def scored_keys(self, scorer_version: str) -> set[str]:
        return set()

    def save_score(self, score: StatementScore) -> None:
        self.scores[score.key] = score


class CheckConsistency:
    def __init__(
        self,
        scorer: Scorer,
        clock: Clock,
        *,
        scales: Sequence[str],
        workers: int = 8,
    ) -> None:
        self._scorer = scorer
        self._clock = clock
        self._scales = tuple(scales)
        self._workers = workers

    def run(
        self,
        entries: Sequence[RegisterEntry],
        speakers: Mapping[str, str],
        axes: Mapping[str, str],
        *,
        sample: int,
        seed: int = 2027,
    ) -> ConsistencyReport:
        scored = [e for e in entries if e.scores]
        chosen = random.Random(seed).sample(scored, min(sample, len(scored)))
        kept = _Kept()
        report = ScoreStatements(
            self._scorer, kept, self._clock, scales=self._scales, workers=self._workers
        ).run(chosen, speakers, axes)
        first: dict[str, dict[str, int]] = {}
        for entry in chosen:
            key = framing_key(entry.annotation.segment_id, entry.annotation.quote)
            if key in kept.scores:
                first[key] = {s.scale: s.score for s in entry.scores}
        return ConsistencyReport(
            scorer_version=self._scorer.version,
            sampled=len(chosen),
            failed=report.failed,
            scales={
                scale: agreement(
                    [
                        (
                            first[key].get(scale),
                            {s.scale: s.score for s in kept.scores[key].scores}.get(scale),
                        )
                        for key in first
                    ]
                )
                for scale in self._scales
            },
        )


def agreement(pairs: Sequence[tuple[int | None, int | None]]) -> ScaleAgreement:
    both = [(a, b) for a, b in pairs if a is not None and b is not None]
    gaps = [abs(a - b) for a, b in both]
    return ScaleAgreement(
        compared=len(both),
        exact=sum(1 for g in gaps if g == 0),
        within_one=sum(1 for g in gaps if g <= 1),
        mean_gap=sum(gaps) / len(gaps) if gaps else 0.0,
        only_once=sum(1 for a, b in pairs if (a is None) != (b is None)),
    )
