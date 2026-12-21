"""Protocols the use cases depend on and the adapters implement.

Small on purpose (CLAUDE.md §3, I): a consumer depends only on what it calls.
TODO: ScoreCalculator, with the scoring use case, if the register ever publishes one.
"""

from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime
from typing import Protocol

from observatoire.domain.annotation import (
    AnnotationContext,
    DimensionAnnotation,
    FramingDraft,
    LLMResponse,
    Prompt,
    RejectedDraft,
    ResponseSchema,
    SegmentAnnotation,
    StatementDraft,
    StatementFraming,
    UsageRecord,
)
from observatoire.domain.models import (
    Candidate,
    CandidateMention,
    CorpusOverview,
    DocumentSegmentation,
    ExtractedText,
    RawDocument,
    Segment,
    Source,
    SourceOutcome,
    SpeechVerdict,
    VoiceCheck,
    VoiceName,
    VoiceTurn,
)
from observatoire.domain.register import Register, RegisterEntry
from observatoire.domain.roster import CandidacyObservation, StoredObservation
from observatoire.domain.scoring import ScoreDraft, StatementScore
from observatoire.domain.watch import RosterEntry, WatchReport


class Clock(Protocol):
    def now(self) -> datetime:
        """Timezone-aware current time."""
        ...


class SourceReader(Protocol):
    def fetch(self, source: Source, since: date | None) -> Iterable[RawDocument]:
        """Documents published on or after `since`; undated documents are always kept."""
        ...


class SpeechCheck(Protocol):
    def check(self, speaker: str, title: str, transcript: str) -> SpeechVerdict:
        """Raises AnnotationUnavailableError or MalformedAnnotationError."""
        ...


class Diarizer(Protocol):
    def diarize(self, audio: bytes, filename: str) -> list[VoiceTurn]:
        """The recording's turns, each with an anonymous voice label. Raises
        SourceUnavailableError when the audio cannot be read now."""
        ...


class VoiceNamer(Protocol):
    def name(
        self, heading: str, turns: Sequence[VoiceTurn], candidates: Mapping[str, str]
    ) -> list[VoiceName]:
        """Who each voice is. `heading`: the video's channel, title and description;
        `candidates`: id -> name and party. Raises AnnotationUnavailableError or
        MalformedAnnotationError."""
        ...

    def confirm(self, heading: str, candidate: str, words: str) -> VoiceCheck:
        """Whether `words`, given to `candidate` (name and party), are theirs, spoken for
        this programme. Raises AnnotationUnavailableError or MalformedAnnotationError."""
        ...


class TextExtractor(Protocol):
    def extract(self, html: str, url: str) -> ExtractedText | None:
        """Main text of a page, or None when there is no usable body."""
        ...


class DocumentRepository(Protocol):
    def exists(self, content_hash: str) -> bool: ...

    def stored_texts(self, source_id: str, url: str) -> list[str]:
        """Texts already stored for this source and URL: earlier versions of a page."""
        ...

    def save(self, document: RawDocument) -> None: ...


class CorpusReader(Protocol):
    def list_documents(self) -> list[RawDocument]: ...


class SourceRunLog(Protocol):
    def record(self, outcome: SourceOutcome) -> None: ...


class SourceRunHistory(Protocol):
    def latest_by_source(self) -> dict[str, SourceOutcome]: ...


class CandidateMatcher(Protocol):
    def match(self, text: str) -> list[CandidateMention]:
        """Candidates named in `text`, with how often."""
        ...


class CorpusRenderer(Protocol):
    def render(self, overview: CorpusOverview) -> str: ...


class Segmenter(Protocol):
    @property
    def version(self) -> str:
        """Changes whenever the rules or their settings change."""
        ...

    def segment(
        self, source: Source, documents: Sequence[RawDocument]
    ) -> list[DocumentSegmentation]:
        """All documents of one source at once: boilerplate is what repeats across them."""
        ...


class SegmentStore(Protocol):
    def segmented_versions(self) -> dict[str, str]:
        """Document content hash -> version of the segmenter that last processed it."""
        ...

    def replace(self, segmentations: Sequence[DocumentSegmentation]) -> None: ...


class SegmentReader(Protocol):
    def list_segmentations(self) -> list[DocumentSegmentation]: ...


class LLMClient(Protocol):
    @property
    def model(self) -> str: ...

    def complete(self, prompt: Prompt, schema: ResponseSchema) -> LLMResponse:
        """Raises AnnotationUnavailableError when no answer can be had now."""
        ...


class Annotator(Protocol):
    @property
    def version(self) -> str:
        """Model, prompt and taxonomy: changes whenever any of them changes."""
        ...

    def annotate(self, segment: Segment, context: AnnotationContext) -> list[StatementDraft]:
        """Proposals only. Raises AnnotationUnavailableError or MalformedAnnotationError."""
        ...


class RelevanceFilter(Protocol):
    def is_relevant(self, text: str) -> bool:
        """Cheap and deterministic: decides which passages are worth annotating."""
        ...


class DraftReviewer(Protocol):
    def review(
        self, segment: Segment, drafts: Sequence[StatementDraft]
    ) -> tuple[list[DimensionAnnotation], list[RejectedDraft]]:
        """Accepted annotations, quoting the passage's own text, and rejections with why."""
        ...


class AnnotationStore(Protocol):
    def annotated_segments(self, annotator_version: str) -> dict[str, str]:
        """Segment id -> hash of the passage text it was annotated on, for this version."""
        ...

    def save_annotation(self, annotation: SegmentAnnotation) -> None: ...


class AnnotationReader(Protocol):
    def list_annotations(self) -> list[SegmentAnnotation]: ...


class Framer(Protocol):
    @property
    def version(self) -> str:
        """Model and prompt: changes whenever either changes."""
        ...

    def frame(self, entry: RegisterEntry, speaker: str, axis_label: str) -> FramingDraft:
        """A proposal. Raises AnnotationUnavailableError or MalformedAnnotationError."""
        ...


class FramingStore(Protocol):
    def framed_keys(self, framer_version: str) -> set[str]: ...

    def save_framing(self, framing: StatementFraming) -> None: ...


class FramingReader(Protocol):
    def list_framings(self) -> list[StatementFraming]: ...


class Scorer(Protocol):
    @property
    def version(self) -> str:
        """Model, prompt and scales: changes whenever any of them changes."""
        ...

    def score(self, entry: RegisterEntry, speaker: str, axis: str) -> ScoreDraft:
        """A proposal. Raises AnnotationUnavailableError or MalformedAnnotationError."""
        ...


class ScoreStore(Protocol):
    def scored_keys(self, scorer_version: str) -> set[str]: ...

    def save_score(self, score: StatementScore) -> None: ...


class UsageTracker(Protocol):
    def record_usage(self, record: UsageRecord) -> None: ...


class RegisterRenderer(Protocol):
    def render(self, register: Register) -> str: ...


class RosterSource(Protocol):
    @property
    def label(self) -> str: ...

    def fetch(self) -> list[RosterEntry]:
        """Raises SourceUnavailableError when the list cannot be read."""
        ...


class CandidacySignals(Protocol):
    """One source of observations on candidacies (domain/roster.py)."""

    @property
    def source_id(self) -> str: ...

    def observe(self, candidates: Sequence[Candidate]) -> list[CandidacyObservation]:
        """Raises SourceUnavailableError when the source cannot be read."""
        ...


class ObservationStore(Protocol):
    def record_observations(
        self, observations: Sequence[CandidacyObservation], seen_at: datetime
    ) -> int:
        """Append the new ones, refresh last_seen_at of those seen again; returns new."""
        ...

    def list_observations(self) -> list[StoredObservation]: ...


class WatchRenderer(Protocol):
    def render(self, report: WatchReport) -> str: ...
