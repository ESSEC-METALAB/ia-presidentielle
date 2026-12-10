"""Use case: segments -> dimension annotations, each one quoting its passage exactly.

Most passages carry no AI-policy statement, and an empty answer is the correct one: it is
stored like any other, so the passage is not sent again. Nothing here retries or coaxes
an annotator that found nothing.
"""

from collections import Counter
from collections.abc import Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import structlog

from observatoire.domain.annotation import (
    AnnotationContext,
    AnnotationReport,
    RejectionReason,
    SegmentAnnotation,
)
from observatoire.domain.errors import AnnotationUnavailableError, MalformedAnnotationError
from observatoire.domain.models import Candidate, RawDocument, Segment, Source, in_window
from observatoire.domain.ports import (
    AnnotationStore,
    Annotator,
    Clock,
    CorpusReader,
    DraftReviewer,
    RelevanceFilter,
    SegmentReader,
)
from observatoire.services.dedup import content_hash

_log = structlog.get_logger(__name__)


@dataclass
class _Tally:
    segments_read: int = 0
    not_relevant: int = 0
    already_annotated: int = 0
    annotated: int = 0
    empty: int = 0
    pending: int = 0
    failed: int = 0
    statements: int = 0
    rejected: Counter[RejectionReason] = field(default_factory=Counter)


@dataclass(frozen=True)
class _Passage:
    segment: Segment
    document: RawDocument
    context: AnnotationContext


class AnnotateDocuments:
    def __init__(
        self,
        *,
        corpus: CorpusReader,
        segments: SegmentReader,
        store: AnnotationStore,
        annotator: Annotator,
        relevance: RelevanceFilter,
        reviewer: DraftReviewer,
        clock: Clock,
        workers: int = 1,
    ) -> None:
        """`workers`: annotator calls at once. The store is written from the calling
        thread only: SQLite connections stay in their thread."""
        self._workers = workers
        self._corpus = corpus
        self._segments = segments
        self._store = store
        self._annotator = annotator
        self._relevance = relevance
        self._reviewer = reviewer
        self._clock = clock

    def run(
        self,
        candidates: Sequence[Candidate],
        sources: Sequence[Source],
        *,
        since: date | None = None,
        limit: int | None = None,
        rebuild: bool = False,
        covered_by: Sequence[str] = (),
    ) -> AnnotationReport:
        """Annotates at most `limit` passages; the rest stay pending for the next run.

        `rebuild` annotates again what this annotator already did, so that changed gates
        or prefilter apply to it too. `covered_by`: annotator versions of cross-verified
        editions. A passage one of them annotated as it is now is not sent again: the
        register shows the verified annotation anyway, so another one would cost a call
        and change nothing.
        """
        version = self._annotator.version
        done = self._covered(covered_by, version)
        if not rebuild:
            done.update(self._store.annotated_segments(version))
        tally = _Tally()
        todo: list[_Passage] = []
        for passage in self._passages(candidates, sources, since):
            tally.segments_read += 1
            segment = passage.segment
            if not self._relevance.is_relevant(segment.text):
                tally.not_relevant += 1
            elif done.get(segment.id) == content_hash(segment.text):
                tally.already_annotated += 1
            elif limit is not None and len(todo) >= limit:
                tally.pending += 1
            else:
                todo.append(passage)
        with ThreadPoolExecutor(max_workers=max(1, self._workers)) as pool:
            futures = {pool.submit(self._annotator.annotate, p.segment, p.context): p for p in todo}
            for future in as_completed(futures):
                self._store_answer(futures[future], future, tally)
        return AnnotationReport(
            annotator_version=version,
            segments_read=tally.segments_read,
            not_relevant=tally.not_relevant,
            already_annotated=tally.already_annotated,
            annotated=tally.annotated,
            empty=tally.empty,
            pending=tally.pending,
            failed=tally.failed,
            statements=tally.statements,
            rejected=dict(tally.rejected),
        )

    def _covered(self, editions: Sequence[str], version: str) -> dict[str, str]:
        covered: dict[str, str] = {}
        for edition in editions:
            if edition != version:
                covered.update(self._store.annotated_segments(edition))
        return covered

    def _passages(
        self, candidates: Sequence[Candidate], sources: Sequence[Source], since: date | None
    ) -> Iterator[_Passage]:
        """Segments of in-window documents of the people on the register, in a stable
        order. Nobody else's text is sent to the model: it would never be shown."""
        people = {candidate.id: candidate for candidate in candidates if candidate.on_register}
        by_id = {source.id: source for source in sources}
        documents = {
            d.content_hash: d
            for d in self._corpus.list_documents()
            if d.source_id in by_id
            and d.candidate_id in people
            and in_window(d.published_on, since)
        }
        segmentations = sorted(self._segments.list_segmentations(), key=lambda s: s.document_hash)
        for segmentation in segmentations:
            document = documents.get(segmentation.document_hash)
            if document is None:
                continue
            context = _context(people[document.candidate_id], by_id[document.source_id], document)
            for segment in segmentation.segments:
                yield _Passage(segment, document, context)

    def _store_answer(self, passage: _Passage, future: Future[Any], tally: _Tally) -> None:
        segment = passage.segment
        try:
            drafts = future.result()
        except (AnnotationUnavailableError, MalformedAnnotationError) as error:
            tally.failed += 1
            _log.warning("annotation_failed", segment_id=segment.id, error=str(error))
            return
        accepted, rejected = self._reviewer.review(segment, drafts)
        self._store.save_annotation(
            SegmentAnnotation(
                segment_id=segment.id,
                segment_hash=content_hash(segment.text),
                annotator_version=self._annotator.version,
                annotated_at=self._clock.now(),
                annotations=tuple(accepted),
                rejected=tuple(rejected),
            )
        )
        tally.annotated += 1
        tally.empty += not accepted
        tally.statements += len(accepted)
        tally.rejected.update(r.reason for r in rejected)
        _log.info(
            "segment_annotated",
            segment_id=segment.id,
            document_id=passage.document.content_hash[:16],
            statements=len(accepted),
            rejected=len(rejected),
        )


def _context(candidate: Candidate, source: Source, document: RawDocument) -> AnnotationContext:
    return AnnotationContext(
        speaker=candidate.name,
        party=candidate.party,
        source_label=source.label,
        trust_level=document.trust_level,
        title=document.title,
        published_on=document.published_on,
    )
