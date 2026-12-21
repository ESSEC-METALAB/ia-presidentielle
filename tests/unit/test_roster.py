"""Candidacies over time: observations kept, the record resolved, contradictions raised."""

from datetime import date, timedelta
from pathlib import Path

import pytest

from observatoire.adapters.reporting.candidacy_note import render_candidacy_note
from observatoire.adapters.reporting.register_data_script import _candidacy
from observatoire.adapters.sources.own_words_signals import OwnWordsSignals
from observatoire.adapters.sources.roster_list_signals import RosterListSignals
from observatoire.adapters.storage.sqlite_repository import SqliteRepository
from observatoire.application.track_roster import TrackRoster
from observatoire.domain.errors import SourceUnavailableError
from observatoire.domain.models import Candidacy, CandidacyStatus, Candidate, TrustLevel
from observatoire.domain.roster import (
    EDITORIAL_SOURCE,
    CandidacyObservation,
    Confidence,
    StoredObservation,
    mark_current,
    resolve,
)
from observatoire.domain.watch import RosterEntry
from support import T0, FrozenClock, InMemoryStore, document, source

LIST_URL = "https://liste.test/candidats.csv"
RECORD = "https://record.test/declaration"


def _person(status: CandidacyStatus, since: date | None = date(2026, 5, 1)) -> Candidate:
    return Candidate(
        id="camille-exemple",
        name="Camille Exemple",
        party="Parti Exemple",
        aliases=("Camille Exemple",),
        candidacy=Candidacy(
            status=status, since=since, checked_on=date(2026, 10, 1), sources=(RECORD,)
        ),
    )


class FakeList:
    label = "Liste fictive"

    def __init__(self, entries: list[RosterEntry], *, fails: bool = False) -> None:
        self.entries = entries
        self.fails = fails

    def fetch(self) -> list[RosterEntry]:
        if self.fails:
            raise SourceUnavailableError(LIST_URL, "HTTP 503")
        return self.entries


def _track(repository: SqliteRepository, outside: FakeList, clock: FrozenClock) -> TrackRoster:
    signals = RosterListSignals(
        outside, source_id="liste", url=LIST_URL, confidence=Confidence.AGGREGATOR
    )
    return TrackRoster(signals=[signals], store=repository, clock=clock)


@pytest.fixture
def repository(tmp_path: Path) -> SqliteRepository:
    return SqliteRepository(tmp_path / "t.db")


def test_a_newer_withdrawal_elsewhere_raises_an_alert_on_a_running_record(
    repository: SqliteRepository,
) -> None:
    outside = FakeList(
        [
            RosterEntry(
                name="Camille Exemple",
                declared_on=date(2026, 5, 1),
                withdrawn_on=date(2026, 11, 21),
            )
        ]
    )

    reading = _track(repository, outside, FrozenClock()).run(
        [_person(CandidacyStatus.DECLARED)], alert_from=Confidence.AGGREGATOR
    )

    (state,) = reading.states
    assert state.published is not None
    assert state.published.status is CandidacyStatus.DECLARED
    assert state.alert is not None
    assert (state.alert.observation.status, state.alert.observation.effective_on) == (
        CandidacyStatus.WITHDRAWN,
        date(2026, 11, 21),
    )


def test_an_older_declaration_elsewhere_is_not_news_after_a_withdrawal(
    repository: SqliteRepository,
) -> None:
    outside = FakeList([RosterEntry(name="Camille Exemple", declared_on=date(2026, 4, 1))])

    reading = _track(repository, outside, FrozenClock()).run(
        [_person(CandidacyStatus.WITHDRAWN, since=date(2026, 10, 11))],
        alert_from=Confidence.AGGREGATOR,
    )

    assert reading.states[0].alert is None


def test_below_the_site_threshold_a_contradiction_is_a_lead_only(
    repository: SqliteRepository,
) -> None:
    outside = FakeList([RosterEntry(name="Camille Exemple", withdrawn_on=date(2026, 11, 21))])

    reading = _track(repository, outside, FrozenClock()).run(
        [_person(CandidacyStatus.DECLARED)], alert_from=Confidence.PARTY
    )

    (state,) = reading.states
    assert state.alert is None
    assert [lead.observation.source_id for lead in state.leads] == ["liste"]


def test_what_a_source_stops_saying_stays_in_the_history_but_no_longer_alerts(
    repository: SqliteRepository,
) -> None:
    outside = FakeList([RosterEntry(name="Camille Exemple", withdrawn_on=date(2026, 11, 21))])
    clock = FrozenClock(step=timedelta(days=1))
    person = _person(CandidacyStatus.DECLARED)
    _track(repository, outside, clock).run([person], alert_from=Confidence.AGGREGATOR)
    outside.entries = [RosterEntry(name="Camille Exemple", declared_on=date(2026, 5, 1))]

    reading = _track(repository, outside, clock).run([person], alert_from=Confidence.AGGREGATOR)

    (state,) = reading.states
    assert state.alert is None
    withdrawn = [o for o in state.history if o.observation.status is CandidacyStatus.WITHDRAWN]
    assert [(o.current, o.first_seen_at) for o in withdrawn] == [(False, T0)]


def test_an_unreadable_source_keeps_what_it_said_current(repository: SqliteRepository) -> None:
    outside = FakeList([RosterEntry(name="Camille Exemple", withdrawn_on=date(2026, 11, 21))])
    clock = FrozenClock(step=timedelta(days=1))
    person = _person(CandidacyStatus.DECLARED)
    _track(repository, outside, clock).run([person], alert_from=Confidence.AGGREGATOR)
    outside.fails = True

    reading = _track(repository, outside, clock).run([person], alert_from=Confidence.AGGREGATOR)

    assert reading.failed_sources == ("liste",)
    assert reading.states[0].alert is not None


def test_reading_the_same_list_twice_adds_nothing(repository: SqliteRepository) -> None:
    outside = FakeList([RosterEntry(name="Camille Exemple", withdrawn_on=date(2026, 11, 21))])
    track = _track(repository, outside, FrozenClock(step=timedelta(hours=1)))

    first = track.run([_person(CandidacyStatus.DECLARED)], alert_from=Confidence.AGGREGATOR)
    second = track.run([_person(CandidacyStatus.DECLARED)], alert_from=Confidence.AGGREGATOR)

    assert (first.new_observations, second.new_observations) == (2, 0)  # record + list


def test_a_change_of_the_editorial_record_is_kept_as_history(
    repository: SqliteRepository,
) -> None:
    outside = FakeList([])
    clock = FrozenClock(step=timedelta(days=1))
    _track(repository, outside, clock).run(
        [_person(CandidacyStatus.DECLARED)], alert_from=Confidence.AGGREGATOR
    )

    reading = _track(repository, outside, clock).run(
        [_person(CandidacyStatus.WITHDRAWN, since=date(2026, 11, 22))],
        alert_from=Confidence.AGGREGATOR,
    )

    history = [
        (o.observation.status, o.current)
        for o in reading.states[0].history
        if o.observation.source_id == EDITORIAL_SOURCE
    ]
    assert history == [(CandidacyStatus.DECLARED, False), (CandidacyStatus.WITHDRAWN, True)]


def test_people_declared_elsewhere_and_absent_here_are_listed(
    repository: SqliteRepository,
) -> None:
    outside = FakeList(
        [
            RosterEntry(name="Dominique Témoin", declared_on=date(2026, 11, 20)),
            RosterEntry(
                name="Alex Parti", declared_on=date(2026, 1, 1), withdrawn_on=date(2026, 2, 1)
            ),
        ]
    )

    reading = _track(repository, outside, FrozenClock()).run(
        [_person(CandidacyStatus.DECLARED)], alert_from=Confidence.AGGREGATOR
    )

    assert [o.observation.name for o in reading.unlisted] == ["Dominique Témoin"]
    assert "Dominique Témoin" in render_candidacy_note(reading)


def test_an_official_list_overrides_the_editorial_record() -> None:
    person = _person(CandidacyStatus.DECLARED)
    official = CandidacyObservation(
        candidate_id=person.id,
        name=person.name,
        status=CandidacyStatus.WITHDRAWN,
        effective_on=date(2027, 3, 10),
        source_id="conseil-constitutionnel",
        source_url="https://officiel.test/liste",
        confidence=Confidence.OFFICIAL,
    )
    stored = mark_current(
        [StoredObservation(observation=official, first_seen_at=T0, last_seen_at=T0)]
    )

    state = resolve(person, stored, alert_from=Confidence.AGGREGATOR)

    assert state.published is not None
    assert state.published.status is CandidacyStatus.WITHDRAWN
    assert state.published_by == "conseil-constitutionnel"
    assert state.alert is None


def test_a_withdrawal_phrase_in_the_candidates_own_words_is_a_lead_never_an_alert() -> None:
    own = source("camille-exemple/rss/blog", trust_level=TrustLevel.OWN_WORDS)
    store = InMemoryStore()
    store.save(
        document(
            "Après réflexion, je retire ma candidature à l\u2019élection présidentielle.",
            source_id=own.id,
            trust_level=TrustLevel.OWN_WORDS,
            published_on=date(2026, 11, 22),
        )
    )
    signals = OwnWordsSignals(
        store, [own], {CandidacyStatus.WITHDRAWN: (r"\bje retire ma candidature\b",)}
    )

    (seen,) = signals.observe([_person(CandidacyStatus.DECLARED)])
    stored = mark_current([StoredObservation(observation=seen, first_seen_at=T0, last_seen_at=T0)])
    state = resolve(_person(CandidacyStatus.DECLARED), stored, alert_from=Confidence.AGGREGATOR)

    assert (seen.confidence, seen.effective_on) == (Confidence.PATTERN, date(2026, 11, 22))
    assert state.alert is None
    assert len(state.leads) == 1


def test_the_site_data_carries_the_alert_and_leaves_pattern_leads_out(
    repository: SqliteRepository,
) -> None:
    outside = FakeList([RosterEntry(name="Camille Exemple", withdrawn_on=date(2026, 11, 21))])
    reading = _track(repository, outside, FrozenClock()).run(
        [_person(CandidacyStatus.DECLARED)], alert_from=Confidence.AGGREGATOR
    )

    data = _candidacy(reading.states[0])

    assert data is not None
    assert data["status"] == "declared"
    alert = data["alert"]
    assert isinstance(alert, dict)
    assert (alert["status"], alert["on"], alert["confidence"]) == (
        "withdrawn",
        "2026-11-21",
        "aggregator",
    )
