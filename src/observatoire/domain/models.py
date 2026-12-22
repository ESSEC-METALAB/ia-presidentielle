"""Domain entities, as frozen Pydantic v2 models: collection, segmentation, corpus.

Annotation lives in `annotation.py`, the public register in `register.py`. TODO:
DimensionScore, once docs/methodology.md settles what a score is, if ever (the register
prototype publishes no score).
"""

from collections.abc import Mapping
from datetime import date
from enum import IntEnum, StrEnum
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field


class TrustLevel(IntEnum):
    """Whose words a source carries (README, "Niveaux de source")."""

    OWN_WORDS = 1
    PARTY = 2
    PRESS = 3
    THIRD_PARTY = 4


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


WAYBACK_CAPTURE = r"^https://web\.archive\.org/web/\d{14}/\S+$"


class CandidacyStatus(StrEnum):
    DECLARED = "declared"
    DESIGNATED = "designated"  # chosen by a party or a primary
    WITHDRAWN = "withdrawn"  # no longer running; kept so that past coverage stays readable
    # Not declared, but tested in first-round polls: a possible candidate, not a candidate.
    PROSPECTIVE = "prospective"


class Candidacy(_Frozen):
    """Where a person stands in the race, with the public sources that establish it."""

    status: CandidacyStatus
    since: date | None = None  # date of the declaration, designation or withdrawal
    checked_on: date
    sources: tuple[str, ...] = Field(min_length=1)
    note: str | None = None  # French, shown on the corpus page


class Candidate(_Frozen):
    id: str = Field(pattern=r"^[a-z0-9-]+$")
    name: str
    party: str
    # Short form shown next to the name, e.g. "LR". Defaults to `party`.
    party_short: str | None = None
    # For alphabetical order and initials, when the last word of `name` is not it
    # ("Le Pen").
    family_name: str | None = None
    aliases: tuple[str, ...] = ()
    candidacy: Candidacy | None = None
    # On the public register or not: an editorial choice, separate from the candidacy,
    # which is a fact. Unset, the register shows the people who are running.
    shown: bool | None = None

    @property
    def surname(self) -> str:
        return self.family_name or self.name.split()[-1]

    @property
    def given_name(self) -> str:
        return self.name.removesuffix(self.surname).strip()

    @property
    def is_running(self) -> bool:
        """Declared or designated. Withdrawn people stay configured, so their past
        coverage stays readable; a prospective one has not declared."""
        return self.candidacy is None or self.candidacy.status in (
            CandidacyStatus.DECLARED,
            CandidacyStatus.DESIGNATED,
        )

    @property
    def on_register(self) -> bool:
        """Shown on the public register: running, and on the editorial list when there is
        one. Someone who has withdrawn, or never declared, is never shown, whatever
        `shown` says (decided on 2026-12-21: the register covers the candidates actually
        in the election). Their stored texts are kept."""
        return self.is_running and self.shown is not False


class Source(_Frozen):
    """Where a candidate's words are read from. `kind` selects the reader."""

    id: str
    candidate_id: str
    kind: str
    url: str
    trust_level: TrustLevel
    # True only when the source itself establishes who is speaking (the Assemblée
    # nationale record names each speaker). Otherwise `trust_level` is a conservative
    # default, confirmed by an editor at review.
    trust_confirmed: bool = False
    label: str
    max_items: int = Field(default=20, ge=1)
    enabled: bool = True
    # Reader-specific settings; each reader validates its own on use.
    options: dict[str, str] = Field(default_factory=dict)


def in_window(published_on: date | None, since: date | None) -> bool:
    """Published on or after `since`. Undated documents are kept: a missing date is
    not evidence of age, and the view says *date non précisée*."""
    return since is None or published_on is None or published_on >= since


class SpeechVerdict(_Frozen):
    """Whether a video's transcript is one person speaking alone, and whether that person
    is the candidate: a transcript does not say who speaks, so an exchange is left out."""

    single_speaker: bool
    speaker_is_person: bool
    reason: str = Field(min_length=1, max_length=400)

    @property
    def kept(self) -> bool:
        return self.single_speaker and self.speaker_is_person


class VoiceTurn(_Frozen):
    """One turn of a diarized recording: an anonymous voice and what it says, in seconds."""

    speaker: str
    start: float
    end: float
    text: str


class VoiceName(_Frozen):
    """Who one anonymous voice is, as a model reads it from what the voice says.

    `who`: a candidate id, "journalist", "other" or "unknown". `evidence`: words of the
    transcript that show it; code checks they are there.
    """

    speaker_id: str
    who: str
    name: str = ""
    sure: bool
    evidence: str = ""


class VoiceNames(_Frozen):
    voices: tuple[VoiceName, ...]


class VoiceCheck(_Frozen):
    """A second reading of the words given to a candidate, before they are published."""

    confirmed: bool
    reason: str = ""


class ExtractedText(_Frozen):
    text: str
    title: str | None
    # None when the page does not state a date. A date is evidence: never guessed.
    published_on: date | None


class RawDocument(_Frozen):
    """A text as collected, with its provenance. Nothing here is analysed yet."""

    source_id: str
    candidate_id: str
    url: str
    title: str | None
    text: str = Field(min_length=1)
    published_on: date | None
    fetched_at: AwareDatetime
    trust_level: TrustLevel
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    # A Wayback Machine capture: /web/<14-digit timestamp>/. The dated-query form
    # (/web/2026/...) only requests the nearest capture and proves nothing.
    archive_url: str | None = Field(default=None, pattern=WAYBACK_CAPTURE)

    @property
    def archived_on(self) -> date | None:
        if self.archive_url is None:
            return None
        stamp = self.archive_url.split("/web/", 1)[1][:8]
        return date(int(stamp[:4]), int(stamp[4:6]), int(stamp[6:8]))


class SourceOutcome(_Frozen):
    """One source in one run. `fetched` counts what the source returned: the liveness signal."""

    run_id: str
    source_id: str
    started_at: AwareDatetime
    duration_ms: int = Field(ge=0)
    status: Literal["ok", "failed"]
    fetched: int = Field(ge=0)
    new: int = Field(ge=0)
    duplicates: int = Field(ge=0)
    # Returned by the source but published before the collection window: not stored.
    out_of_window: int = Field(default=0, ge=0)
    error: str | None = None


class CollectionReport(_Frozen):
    run_id: str
    outcomes: tuple[SourceOutcome, ...]

    @property
    def new_documents(self) -> int:
        return sum(outcome.new for outcome in self.outcomes)

    @property
    def failed_sources(self) -> tuple[str, ...]:
        return tuple(o.source_id for o in self.outcomes if o.status == "failed")

    def kinds_down(self, kind_of: Mapping[str, str], *, at_least: int = 3) -> tuple[str, ...]:
        """Kinds of source (`kind_of`: source id -> kind) that failed as a whole: what an
        expired key or a blocked service looks like. Under `at_least` sources, a kind
        failing is one site down, a normal morning."""
        statuses: dict[str, list[str]] = {}
        for outcome in self.outcomes:
            statuses.setdefault(kind_of.get(outcome.source_id, "?"), []).append(outcome.status)
        return tuple(
            sorted(k for k, s in statuses.items() if len(s) >= at_least and set(s) == {"failed"})
        )


class CandidateMention(_Frozen):
    candidate_id: str
    count: int = Field(ge=1)


# A character range [start, end) in a RawDocument's text.
Span = tuple[int, int]


class ExclusionReason(StrEnum):
    """Why a passage of a document is not part of any segment. Every exclusion is kept."""

    PAGE_NUMBER = "page_number"
    REPEATED_IN_DOCUMENT = "repeated_in_document"
    REPEATED_IN_SOURCE = "repeated_in_source"
    RELATED_LINKS = "related_links"
    INTERFACE_TEXT = "interface_text"
    STAGE_DIRECTION = "stage_direction"
    TOO_SHORT = "too_short"


class ExcludedPassage(_Frozen):
    span: Span
    reason: ExclusionReason


class Segment(_Frozen):
    """A passage small enough to be read, and later annotated, on its own.

    `text` is the document's own text over `spans`, with runs of whitespace collapsed
    to one space and nothing else changed, so every segment points at its exact source
    passage.
    """

    document_hash: str
    index: int = Field(ge=0)
    text: str = Field(min_length=1)
    spans: tuple[Span, ...] = Field(min_length=1)
    mentions: tuple[CandidateMention, ...] = ()

    @property
    def id(self) -> str:
        """Plain property, not a computed field: models round-trip through JSON."""
        return f"{self.document_hash[:16]}-{self.index:03d}"


class DocumentSegmentation(_Frozen):
    document_hash: str
    segmenter_version: str
    segments: tuple[Segment, ...]
    excluded: tuple[ExcludedPassage, ...]

    @property
    def is_empty(self) -> bool:
        """Nothing usable remains: interface text only, interjections only..."""
        return not self.segments


class SourceSegmentation(_Frozen):
    source_id: str
    resegmented: bool  # False when every document was already segmented by this version
    documents: int = Field(ge=0)
    empty_documents: int = Field(ge=0)
    segments: int = Field(ge=0)
    excluded: dict[ExclusionReason, int]


class SegmentationReport(_Frozen):
    segmenter_version: str
    outcomes: tuple[SourceSegmentation, ...]
    unconfigured_documents: int = Field(ge=0)
    out_of_window_documents: int = Field(default=0, ge=0)


class DocumentView(_Frozen):
    document: RawDocument
    # How often the text names its own candidate. Zero is common on party feeds,
    # which carry the whole party's news: attribution by source is a default.
    mentions_of_candidate: int = Field(ge=0)
    segmentation: DocumentSegmentation | None = None


class SourceCorpus(_Frozen):
    source: Source
    documents: tuple[DocumentView, ...]
    last_outcome: SourceOutcome | None


class CandidateCorpus(_Frozen):
    candidate: Candidate
    sources: tuple[SourceCorpus, ...]

    @property
    def monitored(self) -> bool:
        """False when no source is configured: *non suivi*, not *aucune position*."""
        return bool(self.sources)


class CorpusOverview(_Frozen):
    generated_at: AwareDatetime
    candidates: tuple[CandidateCorpus, ...]
    # Stored documents whose source is no longer configured. Counted, never dropped silently.
    unconfigured_documents: int = Field(ge=0)
    # Collection window, and stored documents published before it (kept, not shown).
    window_start: date | None = None
    out_of_window_documents: int = Field(default=0, ge=0)
