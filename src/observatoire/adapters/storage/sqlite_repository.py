"""SQLite storage: documents, run outcomes, segments, annotations, usage (schema.sql)."""

import json
import sqlite3
from collections import defaultdict
from collections.abc import Sequence
from datetime import date, datetime
from importlib import resources
from pathlib import Path

from pydantic import TypeAdapter

from observatoire.domain.annotation import SegmentAnnotation, StatementFraming, UsageRecord
from observatoire.domain.models import (
    CandidacyStatus,
    CandidateMention,
    DocumentSegmentation,
    ExcludedPassage,
    ExclusionReason,
    RawDocument,
    Segment,
    SourceOutcome,
    TrustLevel,
)
from observatoire.domain.roster import CandidacyObservation, Confidence, StoredObservation
from observatoire.domain.scoring import StatementScore

_SCHEMA = resources.files(__package__).joinpath("schema.sql").read_text(encoding="utf-8")
_DOCUMENT_COLUMNS = (
    "content_hash, source_id, candidate_id, url, title, text, published_on, fetched_at,"
    " trust_level, archive_url"
)
_RUN_COLUMNS = (
    "run_id, source_id, started_at, duration_ms, status, fetched, new, duplicates, out_of_window,"
    " error"
)
_LEGACY_RUN = "import-legacy"
_OBSERVATION_COLUMNS = (
    "key, candidate_id, name, status, effective_on, source_id, source_url, confidence,"
    " evidence, first_seen_at, last_seen_at"
)
_MENTIONS = TypeAdapter(tuple[CandidateMention, ...])


class SqliteRepository:
    """DocumentRepository, CorpusReader, SourceRunLog, SourceRunHistory, SegmentStore,
    SegmentReader, AnnotationStore, AnnotationReader and UsageTracker over one file.

    Each write commits on its own, so a crash partway through a long run keeps the
    work already done.
    """

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(path)
        self._connection.row_factory = sqlite3.Row
        self._connection.executescript(_SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Columns added after a database was created. Additive only: nothing is dropped."""
        self._add_column("source_runs", "out_of_window", "INTEGER NOT NULL DEFAULT 0")
        self._add_column("documents", "archive_url", "TEXT")

    def _add_column(self, table: str, column: str, definition: str) -> None:
        columns = {row["name"] for row in self._connection.execute(f"PRAGMA table_info({table})")}
        if column not in columns:
            with self._connection:
                self._connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def close(self) -> None:
        self._connection.close()

    def exists(self, content_hash: str) -> bool:
        query = "SELECT 1 FROM documents WHERE content_hash = ?"
        return self._connection.execute(query, (content_hash,)).fetchone() is not None

    def stored_texts(self, source_id: str, url: str) -> list[str]:
        query = "SELECT text FROM documents WHERE source_id = ? AND url = ?"
        return [row["text"] for row in self._connection.execute(query, (source_id, url))]

    def save(self, document: RawDocument) -> None:
        values = (
            document.content_hash,
            document.source_id,
            document.candidate_id,
            document.url,
            document.title,
            document.text,
            document.published_on.isoformat() if document.published_on else None,
            document.fetched_at.isoformat(),
            int(document.trust_level),
            document.archive_url,
        )
        with self._connection:
            self._connection.execute(
                f"INSERT OR IGNORE INTO documents ({_DOCUMENT_COLUMNS})"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                values,
            )

    def list_documents(self) -> list[RawDocument]:
        rows = self._connection.execute(f"SELECT {_DOCUMENT_COLUMNS} FROM documents")
        return [_document(row) for row in rows]

    def record(self, outcome: SourceOutcome) -> None:
        values = (
            outcome.run_id,
            outcome.source_id,
            outcome.started_at.isoformat(),
            outcome.duration_ms,
            outcome.status,
            outcome.fetched,
            outcome.new,
            outcome.duplicates,
            outcome.out_of_window,
            outcome.error,
        )
        with self._connection:
            self._connection.execute(
                f"INSERT OR REPLACE INTO source_runs ({_RUN_COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?)",
                values,
            )

    def latest_by_source(self) -> dict[str, SourceOutcome]:
        rows = self._connection.execute(
            # The legacy import replays a frozen database: its "ok" says nothing about
            # whether the source answers today, and used to hide every live failure.
            f"SELECT {_RUN_COLUMNS} FROM source_runs AS r WHERE run_id NOT LIKE '{_LEGACY_RUN}%'"
            " AND started_at = (SELECT MAX(started_at) FROM source_runs"
            f" WHERE source_id = r.source_id AND run_id NOT LIKE '{_LEGACY_RUN}%')"
        )
        return {row["source_id"]: _outcome(row) for row in rows}

    def segmented_versions(self) -> dict[str, str]:
        rows = self._connection.execute(
            "SELECT document_hash, segmenter_version FROM segmentations"
        )
        return {row["document_hash"]: row["segmenter_version"] for row in rows}

    def replace(self, segmentations: Sequence[DocumentSegmentation]) -> None:
        """One transaction: a document's old segments never outlive its new ones."""
        hashes = [(s.document_hash,) for s in segmentations]
        with self._connection as connection:
            for table in ("segments", "excluded_passages", "segmentations"):
                connection.executemany(f"DELETE FROM {table} WHERE document_hash = ?", hashes)
            connection.executemany(
                "INSERT INTO segmentations (document_hash, segmenter_version) VALUES (?, ?)",
                [(s.document_hash, s.segmenter_version) for s in segmentations],
            )
            connection.executemany(
                "INSERT INTO segments (document_hash, idx, text, spans, mentions)"
                " VALUES (?,?,?,?,?)",
                [_segment_row(segment) for s in segmentations for segment in s.segments],
            )
            connection.executemany(
                "INSERT INTO excluded_passages (document_hash, start_char, end_char, reason)"
                " VALUES (?,?,?,?)",
                [
                    (s.document_hash, passage.span[0], passage.span[1], passage.reason.value)
                    for s in segmentations
                    for passage in s.excluded
                ],
            )

    def list_segmentations(self) -> list[DocumentSegmentation]:
        segments: dict[str, list[Segment]] = defaultdict(list)
        for row in self._connection.execute("SELECT * FROM segments ORDER BY document_hash, idx"):
            segments[row["document_hash"]].append(_segment(row))
        excluded: dict[str, list[ExcludedPassage]] = defaultdict(list)
        for row in self._connection.execute("SELECT * FROM excluded_passages ORDER BY start_char"):
            excluded[row["document_hash"]].append(
                ExcludedPassage(
                    span=(row["start_char"], row["end_char"]), reason=ExclusionReason(row["reason"])
                )
            )
        return [
            DocumentSegmentation(
                document_hash=document_hash,
                segmenter_version=version,
                segments=tuple(segments[document_hash]),
                excluded=tuple(excluded[document_hash]),
            )
            for document_hash, version in self.segmented_versions().items()
        ]

    def annotated_segments(self, annotator_version: str) -> dict[str, str]:
        rows = self._connection.execute(
            "SELECT segment_id, segment_hash FROM segment_annotations WHERE annotator_version = ?",
            (annotator_version,),
        )
        return {row["segment_id"]: row["segment_hash"] for row in rows}

    def save_annotation(self, annotation: SegmentAnnotation) -> None:
        values = (
            annotation.segment_id,
            annotation.annotator_version,
            annotation.segment_hash,
            annotation.annotated_at.isoformat(),
            len(annotation.annotations),
            annotation.model_dump_json(),
        )
        with self._connection:
            self._connection.execute(
                "INSERT OR REPLACE INTO segment_annotations (segment_id, annotator_version,"
                " segment_hash, annotated_at, statements, payload) VALUES (?,?,?,?,?,?)",
                values,
            )

    def list_annotations(self) -> list[SegmentAnnotation]:
        rows = self._connection.execute(
            "SELECT payload FROM segment_annotations ORDER BY segment_id, annotator_version"
        )
        return [SegmentAnnotation.model_validate_json(row["payload"]) for row in rows]

    def framed_keys(self, framer_version: str) -> set[str]:
        rows = self._connection.execute(
            "SELECT key FROM statement_framings WHERE framer_version = ?", (framer_version,)
        )
        return {row["key"] for row in rows}

    def save_framing(self, framing: StatementFraming) -> None:
        values = (
            framing.key,
            framing.framer_version,
            framing.framed_at.isoformat(),
            framing.framing.value,
            framing.model_dump_json(),
        )
        with self._connection:
            self._connection.execute(
                "INSERT OR REPLACE INTO statement_framings (key, framer_version, framed_at,"
                " framing, payload) VALUES (?,?,?,?,?)",
                values,
            )

    def list_framings(self) -> list[StatementFraming]:
        rows = self._connection.execute(
            "SELECT payload FROM statement_framings ORDER BY key, framed_at"
        )
        return [StatementFraming.model_validate_json(row["payload"]) for row in rows]

    def scored_keys(self, scorer_version: str) -> set[str]:
        rows = self._connection.execute(
            "SELECT key FROM statement_scores WHERE scorer_version = ?", (scorer_version,)
        )
        return {row["key"] for row in rows}

    def save_score(self, score: StatementScore) -> None:
        values = (
            score.key,
            score.scorer_version,
            score.scored_at.isoformat(),
            score.model_dump_json(),
        )
        with self._connection:
            self._connection.execute(
                "INSERT OR REPLACE INTO statement_scores (key, scorer_version, scored_at, payload)"
                " VALUES (?,?,?,?)",
                values,
            )

    def list_scores(self) -> list[StatementScore]:
        rows = self._connection.execute(
            "SELECT payload FROM statement_scores ORDER BY key, scored_at"
        )
        return [StatementScore.model_validate_json(row["payload"]) for row in rows]

    def record_usage(self, record: UsageRecord) -> None:
        values = (
            record.step,
            record.model,
            record.input_tokens,
            record.output_tokens,
            record.recorded_at.isoformat(),
        )
        with self._connection:
            self._connection.execute(
                "INSERT INTO llm_usage (step, model, input_tokens, output_tokens, recorded_at)"
                " VALUES (?,?,?,?,?)",
                values,
            )

    def usage_totals(self) -> list[tuple[str, str, int, int, int]]:
        """(step, model, calls, input tokens, output tokens), for `observatoire usage`."""
        rows = self._connection.execute(
            "SELECT step, model, COUNT(*), SUM(input_tokens), SUM(output_tokens)"
            " FROM llm_usage GROUP BY step, model ORDER BY step, model"
        )
        return [(r[0], r[1], r[2], r[3], r[4]) for r in rows]

    def record_observations(
        self, observations: Sequence[CandidacyObservation], seen_at: datetime
    ) -> int:
        """ObservationStore: append the new, refresh last_seen_at of the rest. One
        transaction, so a source's reading is either wholly current or not at all."""
        stamp = seen_at.isoformat()
        known = {
            row["key"] for row in self._connection.execute("SELECT key FROM candidacy_observations")
        }
        fresh = {o.key: o for o in observations if o.key not in known}
        with self._connection as connection:
            connection.executemany(
                "UPDATE candidacy_observations SET last_seen_at = ? WHERE key = ?",
                [(stamp, o.key) for o in observations if o.key in known],
            )
            connection.executemany(
                f"INSERT INTO candidacy_observations ({_OBSERVATION_COLUMNS})"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                [_observation_row(o, stamp) for o in fresh.values()],
            )
        return len(fresh)

    def list_observations(self) -> list[StoredObservation]:
        rows = self._connection.execute(
            f"SELECT {_OBSERVATION_COLUMNS} FROM candidacy_observations ORDER BY first_seen_at"
        )
        return [_stored_observation(row) for row in rows]


def _segment_row(segment: Segment) -> tuple[str, int, str, str, str]:
    return (
        segment.document_hash,
        segment.index,
        segment.text,
        json.dumps([list(span) for span in segment.spans]),
        _MENTIONS.dump_json(segment.mentions).decode(),
    )


def _segment(row: sqlite3.Row) -> Segment:
    return Segment(
        document_hash=row["document_hash"],
        index=row["idx"],
        text=row["text"],
        spans=tuple((start, end) for start, end in json.loads(row["spans"])),
        mentions=_MENTIONS.validate_json(row["mentions"]),
    )


def _document(row: sqlite3.Row) -> RawDocument:
    published_on = row["published_on"]
    return RawDocument(
        content_hash=row["content_hash"],
        source_id=row["source_id"],
        candidate_id=row["candidate_id"],
        url=row["url"],
        title=row["title"],
        text=row["text"],
        published_on=date.fromisoformat(published_on) if published_on else None,
        fetched_at=datetime.fromisoformat(row["fetched_at"]),
        trust_level=TrustLevel(row["trust_level"]),
        archive_url=row["archive_url"],
    )


def _outcome(row: sqlite3.Row) -> SourceOutcome:
    return SourceOutcome(
        run_id=row["run_id"],
        source_id=row["source_id"],
        started_at=datetime.fromisoformat(row["started_at"]),
        duration_ms=row["duration_ms"],
        status=row["status"],
        fetched=row["fetched"],
        new=row["new"],
        duplicates=row["duplicates"],
        out_of_window=row["out_of_window"],
        error=row["error"],
    )


def _observation_row(o: CandidacyObservation, stamp: str) -> tuple[object, ...]:
    return (
        o.key,
        o.candidate_id,
        o.name,
        o.status.value,
        o.effective_on.isoformat() if o.effective_on else None,
        o.source_id,
        o.source_url,
        int(o.confidence),
        o.evidence,
        stamp,
        stamp,
    )


def _stored_observation(row: sqlite3.Row) -> StoredObservation:
    day = row["effective_on"]
    return StoredObservation(
        observation=CandidacyObservation(
            candidate_id=row["candidate_id"],
            name=row["name"],
            status=CandidacyStatus(row["status"]),
            effective_on=date.fromisoformat(day) if day else None,
            source_id=row["source_id"],
            source_url=row["source_url"],
            confidence=Confidence(row["confidence"]),
            evidence=row["evidence"],
        ),
        first_seen_at=datetime.fromisoformat(row["first_seen_at"]),
        last_seen_at=datetime.fromisoformat(row["last_seen_at"]),
    )
