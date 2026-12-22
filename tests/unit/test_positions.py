"""Positions: the averages the site publishes (domain/positions.py)."""

from observatoire.domain.positions import (
    PositionRules,
    ScoredStatement,
    agrees_with_framing,
    combine_topics,
    document_average,
    is_reported_speech,
    positions,
)

RULES = PositionRules(min_statements=3, min_documents=2, min_topics=2)
NAMES = {"camille-exemple": ("Camille Exemple", "Exemple")}


def _said(axis: str, doc: str, orientation: int, **extra: object) -> ScoredStatement:
    scores = {"orientation": orientation, "concreteness": 3}
    framing = extra.pop("framing", "none")
    own_words = bool(extra.pop("own_words", True))
    scores.update({k: v for k, v in extra.items() if isinstance(v, int)})
    return ScoredStatement(
        candidate_id="camille-exemple",
        axis=axis,
        document=doc,
        quote=str(extra.get("quote", "Nous devons investir dans l'IA.")),
        scores=scores,
        framing=str(framing) if framing else None,
        own_words=own_words,
    )


def test_a_long_document_weighs_as_one_document() -> None:
    average = document_average({"programme": [5] * 300, "entretien": [1]}, RULES)

    assert average.mean == 3.0
    assert (average.statements, average.documents) == (301, 2)


def test_below_the_evidence_minimum_there_is_no_number() -> None:
    one_document = document_average({"programme": [4, 4, 4, 4]}, RULES)
    two_statements = document_average({"a": [4], "b": [4]}, RULES)

    assert one_document.mean is None
    assert not one_document.enough
    assert two_statements.mean is None


def test_topics_weigh_equally_and_only_those_with_enough_evidence() -> None:
    enough_a = document_average({"x": [5, 5], "y": [5]}, RULES)
    enough_b = document_average({"x": [1, 1], "y": [1]}, RULES)
    thin = document_average({"x": [5]}, RULES)

    combined = combine_topics([enough_a, enough_b, thin], RULES)

    assert combined.mean == 3.0


def test_one_topic_with_enough_evidence_gives_no_overall_position() -> None:
    enough = document_average({"x": [5, 5], "y": [5]}, RULES)

    assert combine_topics([enough], RULES).mean is None


def test_a_quote_that_names_the_candidate_is_reported_speech() -> None:
    assert is_reported_speech("Camille Exemple défend une IA souveraine.", NAMES["camille-exemple"])
    assert not is_reported_speech("Je défends une IA souveraine.", NAMES["camille-exemple"])
    assert not is_reported_speech("Exemplaire.", ("Exemple",))  # whole words only


def test_reported_speech_is_not_scored() -> None:
    statements = [
        _said("regulation", f"doc{i}", 1, quote="Camille Exemple veut interdire.") for i in range(3)
    ]

    found = positions(statements, NAMES, RULES)["camille-exemple"]

    assert found.reported == 3
    assert found.by_axis == {}


def test_threat_and_opportunity_count_only_where_they_agree_with_the_framing() -> None:
    assert agrees_with_framing("threat", 4, "threat")
    assert agrees_with_framing("threat", 4, "both")
    assert not agrees_with_framing("threat", 4, "none")
    assert not agrees_with_framing("threat", 1, "threat")
    assert agrees_with_framing("opportunity", 1, "threat")
    assert not agrees_with_framing("opportunity", 2, None)


def test_the_overall_position_combines_topic_averages_not_statements() -> None:
    # Ten statements at 5 on one topic, three at 1 on another: the statement mean would be
    # 4.1; the position is the mean of the two topics, 3.
    statements = [_said("souverainete", f"s{i}", 5) for i in range(10)] + [
        _said("regulation", f"r{i}", 1) for i in range(3)
    ]

    found = positions(statements, NAMES, RULES)["camille-exemple"]

    assert found.overall["orientation"].mean == 3.0


def test_a_disagreeing_threat_score_is_set_aside() -> None:
    statements = [_said("regulation", f"d{i}", 2, threat=4, framing="none") for i in range(3)]
    statements += [_said("regulation", f"e{i}", 2, threat=4, framing="threat") for i in range(3)]

    found = positions(statements, NAMES, RULES)["camille-exemple"]

    assert found.set_aside == 3
    assert found.framing["threat"].mean == 4.0


def test_a_partys_words_are_shown_but_not_scored() -> None:
    party = [_said("travail", f"blog-{i}", 5, own_words=False) for i in range(4)]
    own = [_said("travail", "discours", 1), _said("travail", "entretien", 1)] * 2

    found = positions(party + own, NAMES, RULES)["camille-exemple"]

    assert found.by_axis["travail"]["orientation"].mean == 1.0
    assert found.not_own == 4
    assert found.reported == 0


def test_a_candidate_with_only_party_statements_has_no_position() -> None:
    party = [_said(axis, f"blog-{i}", 4, own_words=False) for i in range(4) for axis in ("a", "b")]

    found = positions(party, NAMES, RULES)["camille-exemple"]

    assert not found.overall["orientation"].enough


def test_a_document_on_two_topics_counts_once_in_the_overall_documents() -> None:
    statements = [_said(axis, f"d{i}", 3) for axis in ("a", "b") for i in range(3)]

    overall = positions(statements, NAMES, RULES)["camille-exemple"].overall["orientation"]

    assert (overall.mean, overall.statements, overall.documents) == (3.0, 6, 3)
