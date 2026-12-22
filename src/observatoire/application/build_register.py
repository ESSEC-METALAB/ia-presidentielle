"""Use case: stored documents, segments and annotations -> the public register.

Provenance is joined here, from the stored document, never taken from an annotation.
Only levels 1 and 2 (the candidate's or the party's own words) become statements: press
and third parties never do, however cleanly they were annotated.

Each passage shows one annotation: a cross-verified edition's when one covers it, else
the automatic annotator's (domain/annotation.py, `published_annotations`). Passages about
AI that nobody has annotated yet are counted as pending, per candidate, so the site never
says "aucune position identifiée" about text it has not read.
"""

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from observatoire.domain.annotation import (
    Dimension,
    SegmentAnnotation,
    StatementFraming,
    framing_key,
    published_annotations,
)
from observatoire.domain.models import (
    Candidate,
    RawDocument,
    Segment,
    Source,
    TrustLevel,
    in_window,
)
from observatoire.domain.ports import (
    AnnotationReader,
    Clock,
    CorpusReader,
    RelevanceFilter,
    SegmentReader,
)
from observatoire.domain.register import Register, RegisterCandidate, RegisterEntry
from observatoire.domain.scoring import StatementScore
from observatoire.services.dedup import content_hash

_PUBLISHABLE = frozenset({TrustLevel.OWN_WORDS, TrustLevel.PARTY})
# A new framer or scorer version is shown once it covers this share of the statements the
# best covered version does.
_TAKEOVER_SHARE = 0.8


@dataclass(frozen=True)
class _Passage:
    segment: Segment
    document: RawDocument
    source: Source


class BuildRegister:
    def __init__(
        self,
        *,
        corpus: CorpusReader,
        segments: SegmentReader,
        annotations: AnnotationReader,
        relevance: RelevanceFilter,
        clock: Clock,
    ) -> None:
        self._corpus = corpus
        self._segments = segments
        self._annotations = annotations
        self._relevance = relevance
        self._clock = clock

    def build(
        self,
        candidates: Sequence[Candidate],
        sources: Sequence[Source],
        dimensions: Sequence[Dimension],
        *,
        since: date | None = None,
        verified: Sequence[str] = (),
        framings: Sequence[StatementFraming] = (),
        scores: Sequence[StatementScore] = (),
        excluded: frozenset[str] = frozenset(),
    ) -> Register:
        """`verified`: annotator versions of cross-verified editions, in precedence order.
        `excluded`: URLs of documents an editor left out (config/register.yaml)."""
        shown = [c for c in candidates if c.on_register]
        documents = self._documents({c.id for c in shown}, sources, since, excluded)
        read = {d.source_id for d in documents.values()}
        passages = self._current_passages(documents, sources)
        hashes = {pid: content_hash(p.segment.text) for pid, p in passages.items()}
        # An annotation naming an axis that no longer exists (the taxonomy changed) is not
        # shown: its passage is pending until the current annotator reads it again.
        known = {dimension.id for dimension in dimensions}
        usable = [
            a
            for a in self._annotations.list_annotations()
            if all(statement.dimension in known for statement in a.annotations)
        ]
        chosen = published_annotations(usable, hashes, verified)
        return Register(
            generated_at=self._clock.now(),
            window_start=since,
            dimensions=tuple(dimensions),
            candidates=tuple(_listed(candidate, sources, read) for candidate in shown),
            entries=_scored(_framed(_entries(passages, chosen, verified), framings), scores),
            annotators=_annotators(chosen, verified),
            pending=self._pending(passages, chosen),
            left_out=tuple(c for c in candidates if not c.on_register),
            documents=dict(Counter(d.source_id for d in documents.values())),
        )

    def _documents(
        self,
        people: set[str],
        sources: Sequence[Source],
        since: date | None,
        excluded: frozenset[str],
    ) -> dict[str, RawDocument]:
        """Shown people's level-1 and level-2 documents in the window, by content hash."""
        publishable = {
            s.id for s in sources if s.candidate_id in people and s.trust_level in _PUBLISHABLE
        }
        return {
            d.content_hash: d
            for d in self._corpus.list_documents()
            if d.source_id in publishable
            and in_window(d.published_on, since)
            and d.url not in excluded
        }

    def _current_passages(
        self, documents: dict[str, RawDocument], sources: Sequence[Source]
    ) -> dict[str, _Passage]:
        """Passages of the documents the register reads, with their source."""
        by_source = {s.id: s for s in sources}
        return {
            segment.id: _Passage(segment, document, by_source[document.source_id])
            for segmentation in self._segments.list_segmentations()
            if (document := documents.get(segmentation.document_hash)) is not None
            for segment in segmentation.segments
        }

    def _pending(
        self, passages: dict[str, _Passage], chosen: dict[str, SegmentAnnotation]
    ) -> dict[str, int]:
        pending: Counter[str] = Counter(
            passage.document.candidate_id
            for pid, passage in passages.items()
            if pid not in chosen and self._relevance.is_relevant(passage.segment.text)
        )
        return dict(pending)


def _entries(
    passages: dict[str, _Passage],
    chosen: dict[str, SegmentAnnotation],
    verified: Sequence[str],
) -> tuple[RegisterEntry, ...]:
    entries = [
        RegisterEntry(
            annotation=statement,
            document=passages[pid].document,
            source=passages[pid].source,
            annotator_version=annotation.annotator_version,
            verified=annotation.annotator_version in verified,
        )
        for pid, annotation in chosen.items()
        for statement in annotation.annotations
    ]
    return tuple(sorted(_repeats_out(_one_per_quote(entries)), key=lambda e: e.annotation.id))


def _current_version(
    ordered: Sequence[tuple[str, str]], entries: Sequence[RegisterEntry]
) -> str | None:
    """The one version shown, from (version, statement key) pairs, oldest first: the most
    recent that covers nearly as many of these statements as the best covered one.

    After a prompt or model change the new version takes over once it has read most of
    the register. Until then the previous one stays: a run cut short by an outage must
    not empty the page of every score but the few it had time to redo."""
    shown = {framing_key(e.annotation.segment_id, e.annotation.quote) for e in entries}
    covered: dict[str, set[str]] = {}
    for version, key in ordered:
        keys = covered.pop(version, set())  # moved to the end: the most recent last
        covered[version] = keys | ({key} & shown)
    if not covered:
        return None
    enough = _TAKEOVER_SHARE * max(len(keys) for keys in covered.values())
    return next(v for v, keys in reversed(covered.items()) if len(keys) >= enough)


def _framed(
    entries: tuple[RegisterEntry, ...], framings: Sequence[StatementFraming]
) -> tuple[RegisterEntry, ...]:
    """Each statement with its framing from the current framer, if it has one: never two
    framers on one page (see `_current_version`)."""
    ordered = sorted(framings, key=lambda f: f.framed_at)
    current = _current_version([(f.framer_version, f.key) for f in ordered], entries)
    latest = {f.key: f for f in ordered if f.framer_version == current}
    return tuple(
        entry.model_copy(update={"framing": found.framing})
        if (found := latest.get(framing_key(entry.annotation.segment_id, entry.annotation.quote)))
        else entry
        for entry in entries
    )


def _scored(
    entries: tuple[RegisterEntry, ...], scores: Sequence[StatementScore]
) -> tuple[RegisterEntry, ...]:
    """Each statement with its scores from the current scorer, if it has any (see
    `_current_version`). Averages over a mix of two grids would compare numbers that do
    not mean the same thing."""
    ordered = sorted(scores, key=lambda s: s.scored_at)
    current = _current_version([(s.scorer_version, s.key) for s in ordered], entries)
    latest = {s.key: s for s in ordered if s.scorer_version == current}
    return tuple(
        entry.model_copy(update={"scores": found.scores})
        if (found := latest.get(framing_key(entry.annotation.segment_id, entry.annotation.quote)))
        else entry
        for entry in entries
    )


def _annotators(chosen: dict[str, SegmentAnnotation], verified: Sequence[str]) -> tuple[str, ...]:
    used = {a.annotator_version for a in chosen.values()}
    return tuple(sorted(used, key=lambda v: (v not in verified, v)))


def _one_per_quote(entries: Sequence[RegisterEntry]) -> list[RegisterEntry]:
    """One statement per person, page and quote.

    A standing page that is rewritten is stored again under a new content hash, so its
    unchanged sentences come back as new passages. Shown twice, they would count twice.
    The copy kept is the archived one, else the most recently fetched.
    """
    kept: dict[tuple[str, str, str], RegisterEntry] = {}
    for entry in entries:
        key = (entry.document.candidate_id, entry.document.url, entry.annotation.quote)
        current = kept.get(key)
        if current is None or _preferred(entry) > _preferred(current):
            kept[key] = entry
    return list(kept.values())


def _repeats_out(entries: Sequence[RegisterEntry]) -> list[RegisterEntry]:
    """One statement per person and quote, whatever the channel.

    The same sentence posted on X, Instagram, Facebook and LinkedIn, or a speech on the
    blog and again on a media channel, is one statement. Counted once per copy, it
    weighed several times in every count and average, and its copies could be filed
    under different axes. The copy kept: a cross-verified one, then any copy before a
    media channel's (a machine transcript of a broadcast), the candidate's own words
    before the party's, the earliest published (the original), then the archived and
    most recently fetched."""
    kept: dict[tuple[str, str], RegisterEntry] = {}
    for entry in sorted(entries, key=_original_first):
        kept.setdefault(_said(entry), entry)
    return list(kept.values())


def _original_first(entry: RegisterEntry) -> tuple[bool, bool, int, date, bool, str]:
    archived, fetched = _preferred(entry)
    return (
        not entry.verified,
        entry.source.kind == "media",
        int(entry.document.trust_level),
        entry.document.published_on or date.max,
        not archived,
        # Most recently fetched first: the inverted ISO string sorts it ahead.
        "".join(chr(0x10FFFF - ord(c)) for c in fetched),
    )


def _said(entry: RegisterEntry) -> tuple[str, str]:
    """Who said it and what, whatever the case, punctuation and spacing."""
    words = re.findall(r"\w+", entry.annotation.quote.lower())
    return entry.document.candidate_id, " ".join(words)


def _preferred(entry: RegisterEntry) -> tuple[bool, str]:
    return entry.document.archive_url is not None, entry.document.fetched_at.isoformat()


def _listed(candidate: Candidate, sources: Sequence[Source], read: set[str]) -> RegisterCandidate:
    own = [s for s in sources if s.candidate_id == candidate.id]
    return RegisterCandidate(
        candidate=candidate,
        sources=tuple(s for s in own if s.enabled),
        stopped=tuple(s for s in own if not s.enabled and s.id in read),
        heard=any(s.kind == "media" and s.id in read for s in own),
    )
