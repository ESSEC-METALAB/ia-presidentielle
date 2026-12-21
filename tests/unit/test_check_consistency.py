"""The consistency check: a second reading, compared with the published one."""

from observatoire.application.check_consistency import CheckConsistency, agreement
from observatoire.domain.annotation import DimensionAnnotation
from observatoire.domain.register import RegisterEntry
from observatoire.domain.scoring import ScaleDraft, ScaleScore, ScoreDraft
from support import FrozenClock, document, source

QUOTE = "Nous investirons 10 milliards d'euros dans l'IA d'ici 2030."


def _entry(quote: str = QUOTE) -> RegisterEntry:
    statement = DimensionAnnotation(
        segment_id="abc-000",
        index=0,
        dimension="financement",
        quote=quote,
        quote_span=(0, len(quote)),
        summary_fr="Résumé.",
        summary_en="Summary.",
        context_fr="Contexte.",
        context_en="Context.",
        gloss_en="Gloss.",
    )
    return RegisterEntry(
        annotation=statement, document=document(quote), source=source(), annotator_version="v1"
    )


def _published(entry: RegisterEntry, **scores: int) -> RegisterEntry:
    return entry.model_copy(
        update={
            "scores": tuple(
                ScaleScore(scale=k, score=v, reason_fr="r", reason_en="r", evidence="10 milliards")
                for k, v in scores.items()
            )
        }
    )


class _Again:
    """Answers the second reading: orientation 4, concreteness 5."""

    version = "s1"

    def __init__(self) -> None:
        self.asked = 0

    def score(self, entry: RegisterEntry, speaker: str, axis: str) -> ScoreDraft:
        self.asked += 1
        return ScoreDraft(
            scores=tuple(
                ScaleDraft(scale=k, score=v, reason_fr="r", reason_en="r", evidence="10 milliards")
                for k, v in (("orientation", 4), ("concreteness", 5))
            )
        )


def test_agreement_counts_exact_within_one_and_the_mean_gap() -> None:
    found = agreement([(3, 3), (3, 4), (1, 4), (2, None)])

    assert (found.compared, found.exact, found.within_one, found.only_once) == (3, 1, 2, 1)
    assert found.mean_gap == 4 / 3


def test_the_second_reading_is_compared_with_the_published_one_and_not_saved() -> None:
    scorer = _Again()
    entries = [_published(_entry(), orientation=4, concreteness=3), _entry(QUOTE + " Bis.")]

    report = CheckConsistency(
        scorer, FrozenClock(), scales=("orientation", "concreteness"), workers=1
    ).run(entries, {}, {}, sample=10)

    assert scorer.asked == 1  # only statements with published scores are sampled
    assert report.scales["orientation"].exact == 1
    assert report.scales["concreteness"].mean_gap == 2.0
