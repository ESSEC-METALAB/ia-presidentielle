"""CandidacySignals from the candidates' own texts already collected (tier 1 sources).

A phrase such as « je ne serai pas candidat » in a person's own channel is a strong hint
and a weak proof: it may be conditional, quoted, or about another election. Every match
is therefore an observation of `Confidence.PATTERN`, a lead for the editors' note,
never shown on the site. The patterns live in config/watch.yaml.
"""

import re
from collections.abc import Sequence

from observatoire.domain.models import CandidacyStatus, Candidate, Source, TrustLevel
from observatoire.domain.ports import CorpusReader
from observatoire.domain.roster import CandidacyObservation, Confidence

_CONTEXT_CHARS = 120


class OwnWordsSignals:
    def __init__(
        self,
        corpus: CorpusReader,
        sources: Sequence[Source],
        patterns: dict[CandidacyStatus, Sequence[str]],
        *,
        source_id: str = "own-words",
    ) -> None:
        self._corpus = corpus
        self._own = {s.id for s in sources if s.trust_level is TrustLevel.OWN_WORDS}
        self._patterns = {
            status: re.compile("|".join(f"(?:{p})" for p in found), re.IGNORECASE)
            for status, found in patterns.items()
            if found
        }
        self._source_id = source_id

    @property
    def source_id(self) -> str:
        return self._source_id

    def observe(self, candidates: Sequence[Candidate]) -> list[CandidacyObservation]:
        people = {c.id: c for c in candidates}
        found: list[CandidacyObservation] = []
        for document in self._corpus.list_documents():
            person = people.get(document.candidate_id)
            if person is None or document.source_id not in self._own:
                continue
            for status, pattern in self._patterns.items():
                match = pattern.search(document.text)
                if match is None:
                    continue
                start = max(0, match.start() - _CONTEXT_CHARS // 2)
                found.append(
                    CandidacyObservation(
                        candidate_id=person.id,
                        name=person.name,
                        status=status,
                        effective_on=document.published_on,
                        source_id=self._source_id,
                        source_url=document.url,
                        confidence=Confidence.PATTERN,
                        evidence=" ".join(document.text[start : start + _CONTEXT_CHARS].split()),
                    )
                )
        return found
