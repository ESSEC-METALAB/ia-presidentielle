"""Positions: the averages the site publishes, computed once, here, by pure functions.

The rules, each one published on the methodology page (config/scoring.yaml):

1. Which statements count. A statement shown on the register counts in the averages,
   except reported speech: a quote that names the candidate in the third person
   (« Gabriel Attal défend… ») is a party's or a journalist's account of the position,
   not the position in the candidate's words. It stays in the feed; it is not scored.
2. One document, one voice. A candidate x topic average is the mean, over the documents,
   of each document's mean. A 300-statement programme counts as one document, as much as
   one interview: what is measured is the position, not how much text a campaign wrote.
3. Enough evidence or no number. An average is published only when it rests on at least
   `min_statements` statements from at least `min_documents` documents. Below that, the
   site shows « données insuffisantes » and the cell enters no verdict and no gap.
4. Several topics: an equal-weight mean of the topics that have enough evidence, and only
   when at least `min_topics` do. No weight is learnt from the data: the result for one
   candidate never moves because another candidate said something.
5. Threat and opportunity: a score counts only when it agrees with the framing the
   statement was given separately (two readings of the same quote). A threat of 3 or
   more on a statement framed as neither threat nor both is set aside, and so is a
   statement framed as a threat with a threat score of 1; likewise for opportunity.
   Two readings that disagree are not evidence of either.
6. Whose words. Only statements from a source of the candidate's own words (tier 1:
   their site, account, speech, interview) are scored. A party's communiqué or blog
   (tier 2) may be written by staff and speak for the party: it stays in the feed,
   with its tier shown, and enters no average.
"""

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace

from pydantic import BaseModel, ConfigDict, Field

THREAT = "threat"
OPPORTUNITY = "opportunity"
_FRAMINGS_FOR = {THREAT: ("threat", "both"), OPPORTUNITY: ("opportunity", "both")}


class PositionRules(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    min_statements: int = Field(default=3, ge=1)
    min_documents: int = Field(default=2, ge=1)
    min_topics: int = Field(default=2, ge=1)


@dataclass(frozen=True)
class ScoredStatement:
    candidate_id: str
    axis: str
    document: str  # the document's URL: statements of one document weigh as one
    quote: str
    scores: Mapping[str, int]
    framing: str | None = None  # opportunity | threat | both | none | None (not framed)
    own_words: bool = True  # tier 1: the candidate's own words. False: party (tier 2)


@dataclass(frozen=True)
class Average:
    mean: float | None  # None when there is not enough evidence: never shown as a number
    statements: int
    documents: int

    @property
    def enough(self) -> bool:
        return self.mean is not None

    def as_json(self) -> dict[str, object]:
        return {
            "m": round(self.mean, 3) if self.mean is not None else None,
            "n": self.statements,
            "docs": self.documents,
            "enough": self.enough,
        }


@dataclass(frozen=True)
class CandidatePositions:
    by_axis: dict[str, dict[str, Average]] = field(default_factory=dict)  # axis -> scale
    overall: dict[str, Average] = field(default_factory=dict)  # orientation, concreteness
    framing: dict[str, Average] = field(default_factory=dict)  # threat, opportunity
    reported: int = 0  # statements not scored: reported speech
    set_aside: int = 0  # threat/opportunity scores that disagreed with the framing
    not_own: int = 0  # statements not scored: a party's words, not the candidate's


def is_reported_speech(quote: str, names: Iterable[str]) -> bool:
    """The quote names the candidate: someone else is reporting what they think."""
    return any(re.search(rf"(?<!\w){re.escape(name)}(?!\w)", quote) for name in names if name)


def document_average(values: Mapping[str, Sequence[int]], rules: PositionRules) -> Average:
    """`values`: document -> scores. Mean of document means, or None below the rules."""
    documents = {doc: list(v) for doc, v in values.items() if v}
    statements = sum(len(v) for v in documents.values())
    if statements < rules.min_statements or len(documents) < rules.min_documents:
        return Average(None, statements, len(documents))
    means = [sum(v) / len(v) for v in documents.values()]
    return Average(sum(means) / len(means), statements, len(documents))


def combine_topics(averages: Iterable[Average], rules: PositionRules) -> Average:
    """Equal weight per topic with enough evidence; None under `min_topics` of them."""
    found = list(averages)
    usable = [a.mean for a in found if a.mean is not None]
    statements = sum(a.statements for a in found)
    documents = sum(a.documents for a in found)
    if len(usable) < rules.min_topics:
        return Average(None, statements, documents)
    return Average(sum(usable) / len(usable), statements, documents)


def agrees_with_framing(scale: str, score: int, framing: str | None) -> bool:
    if framing is None:
        return False  # one reading only: nothing to cross-check it against
    framed = framing in _FRAMINGS_FOR[scale]
    return score >= 2 if framed else score <= 2


def positions(
    statements: Sequence[ScoredStatement],
    names: Mapping[str, Sequence[str]],
    rules: PositionRules,
) -> dict[str, CandidatePositions]:
    """`names`: candidate id -> the names that, in a quote, make it reported speech."""
    by_candidate: dict[str, list[ScoredStatement]] = defaultdict(list)
    for statement in statements:
        by_candidate[statement.candidate_id].append(statement)
    return {cid: _candidate(mine, names.get(cid, ()), rules) for cid, mine in by_candidate.items()}


def _candidate(
    mine: Sequence[ScoredStatement], names: Sequence[str], rules: PositionRules
) -> CandidatePositions:
    theirs = [s for s in mine if s.own_words]
    own = [s for s in theirs if not is_reported_speech(s.quote, names)]
    by_axis: dict[str, dict[str, Average]] = {}
    for axis in sorted({s.axis for s in own}):
        on_axis = [s for s in own if s.axis == axis]
        by_axis[axis] = {
            scale: document_average(_by_document(on_axis, scale), rules)
            for scale in ("orientation", "concreteness")
        }
    overall = {
        # A document that covers three topics is one document, not three.
        scale: replace(
            combine_topics((cells[scale] for cells in by_axis.values()), rules),
            documents=len(_by_document(own, scale)),
        )
        for scale in ("orientation", "concreteness")
    }
    framing, set_aside = {}, 0
    for scale in (THREAT, OPPORTUNITY):
        kept = [
            s
            for s in own
            if scale in s.scores and agrees_with_framing(scale, s.scores[scale], s.framing)
        ]
        set_aside += sum(1 for s in own if scale in s.scores) - len(kept)
        framing[scale] = document_average(_by_document(kept, scale), rules)
    return CandidatePositions(
        by_axis=by_axis,
        overall=overall,
        framing=framing,
        reported=len(theirs) - len(own),
        set_aside=set_aside,
        not_own=len(mine) - len(theirs),
    )


def _by_document(statements: Iterable[ScoredStatement], scale: str) -> dict[str, list[int]]:
    found: dict[str, list[int]] = defaultdict(list)
    for statement in statements:
        if scale in statement.scores:
            found[statement.document].append(statement.scores[scale])
    return found
