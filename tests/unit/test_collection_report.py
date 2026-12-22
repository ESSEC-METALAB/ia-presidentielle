"""Which failures make a morning's collection a failed one (domain/models.py)."""

from observatoire.domain.models import CollectionReport, SourceOutcome
from support import FrozenClock


def _report(**statuses: str) -> CollectionReport:
    return CollectionReport(
        run_id="r",
        outcomes=tuple(
            SourceOutcome.model_validate(
                {
                    "run_id": "r",
                    "source_id": source_id,
                    "started_at": FrozenClock().now(),
                    "duration_ms": 1,
                    "status": status,
                    "fetched": 0,
                    "new": 0,
                    "duplicates": 0,
                }
            )
            for source_id, status in statuses.items()
        ),
    )


KINDS = {"x1": "social", "x2": "social", "x3": "social", "f1": "rss", "f2": "rss", "p1": "pdf"}


def test_a_kind_of_source_failing_as_a_whole_is_an_outage() -> None:
    report = _report(x1="failed", x2="failed", x3="failed", f1="ok", f2="ok", p1="ok")

    assert report.kinds_down(KINDS) == ("social",)


def test_a_few_sources_down_is_a_normal_morning() -> None:
    report = _report(x1="failed", x2="failed", x3="ok", f1="failed", f2="failed", p1="failed")

    assert report.kinds_down(KINDS) == ()
