import numpy as np
import pytest

from observatoire import voiceprint as vp
from observatoire.voiceprint import Voice

DIM = 8


def axis(i, noise=0.0, n=1, seed=0):
    """``n`` unit vectors near basis vector ``i``."""
    rng = np.random.default_rng(seed)
    x = np.zeros((n, DIM))
    x[:, i] = 1.0
    return vp.unit(x + noise * rng.standard_normal((n, DIM)))


REFS = {"gabriel-attal": axis(0)[0], "jean-luc-melenchon": axis(1)[0], "jordan-bardella": axis(2)[0]}


def voice(speaker, i, seconds=120.0, noise=0.1, n=20):
    return Voice(speaker=speaker, seconds=seconds, chunks=axis(i, noise, n, seed=speaker))


# --- matching ------------------------------------------------------------------

def test_the_voice_that_matches_the_reference_is_the_candidate():
    journalist = voice(0, 5)
    guest = voice(1, 0)
    assert vp.voices_of("gabriel-attal", [journalist, guest], REFS) == {1}


def test_no_matching_voice_means_no_one_is_named():
    """An editorialist talking about a candidate is not the candidate."""
    assert vp.voices_of("gabriel-attal", [voice(0, 5), voice(1, 6)], REFS) == set()


def test_a_candidate_split_into_two_voices_keeps_both():
    assert vp.voices_of("gabriel-attal", [voice(0, 0), voice(3, 0), voice(1, 5)], REFS) == {0, 3}


def test_another_candidate_in_the_same_video_is_not_this_one():
    both = [voice(0, 0), voice(1, 1)]
    assert vp.voices_of("gabriel-attal", both, REFS) == {0}
    assert vp.voices_of("jean-luc-melenchon", both, REFS) == {1}


def test_a_short_sound_bite_is_not_enough():
    assert vp.voices_of("gabriel-attal", [voice(0, 0, seconds=vp.MIN_VOICE_S - 1)], REFS) == set()


def test_a_voice_merged_with_another_fails_on_agreement():
    """A host merged with the guest: the average may still sit near the guest,
    but half the chunks are someone else's. Measured on Télématin, 2026-12-07."""
    mixed = Voice(speaker=0, seconds=300.0,
                  chunks=np.concatenate([axis(0, 0.05, 10), axis(5, 0.05, 10, seed=1)]))
    (v,) = vp.judge([mixed], REFS, "gabriel-attal")
    assert v.agree < vp.MATCH_AGREE
    assert vp.voices_of("gabriel-attal", [mixed], REFS) == set()


def test_a_person_without_a_reference_cannot_be_judged():
    with pytest.raises(KeyError, match="no voice reference"):
        vp.judge([voice(0, 0)], REFS, "olivier-faure")


# --- reference windows ---------------------------------------------------------

def test_times_read_as_seconds():
    assert [vp.seconds(t) for t in ("0:00", "12:49", "1:02:03", 90)] == [0, 769, 3723, 90]
    with pytest.raises(ValueError, match="not a time"):
        vp.seconds("12m49")


def test_a_window_too_short_to_learn_a_voice_is_refused():
    people = [{"slug": "a", "voice": [{"url": "u", "from": "1:00", "to": "1:30"}]}]
    with pytest.raises(ValueError, match="shorter than"):
        vp.windows(people)


def test_the_fingerprint_changes_with_the_windows_and_the_model():
    w = [vp.Window("a", "u", 0, 600)]
    assert vp.fingerprint(w, "m1") != vp.fingerprint(w, "m2")
    assert vp.fingerprint(w, "m1") != vp.fingerprint([vp.Window("a", "u", 0, 601)], "m1")
    b = vp.Window("b", "v", 0, 600)
    assert vp.fingerprint([*w, b], "m1") == vp.fingerprint([b, *w], "m1")


# --- building references -------------------------------------------------------

PEOPLE = [
    {"slug": "gabriel-attal", "voice": [{"url": "a1", "from": "0:00", "to": "5:00"},
                                        {"url": "a2", "from": "0:00", "to": "5:00"}]},
    {"slug": "jean-luc-melenchon", "voice": [{"url": "m1", "from": "0:00", "to": "5:00"},
                                             {"url": "m2", "from": "0:00", "to": "5:00"}]},
    {"slug": "olivier-faure"},  # no voice: simply absent from the references
]


def fake(who):
    """``audio`` returns the URL; ``listen_voices`` maps it to voices."""
    def listen_voices(url):
        return who[url]
    return listen_voices, (lambda url, start, end: url)


def test_references_take_the_longest_voice_of_each_window():
    warmup = voice(9, 5, seconds=30)
    who = {"a1": [voice(0, 0), warmup], "a2": [voice(0, 0)],
           "m1": [voice(0, 1)], "m2": [voice(0, 1)]}
    listen_voices, audio = fake(who)
    refs, report = vp.build(PEOPLE, listen_voices, audio)
    assert set(refs) == {"gabriel-attal", "jean-luc-melenchon"}
    assert float(refs["gabriel-attal"] @ REFS["gabriel-attal"]) > 0.95
    assert report.problems == []


def test_a_window_holding_someone_else_is_caught():
    """The warm-up act talks longest in one window: the person's windows disagree."""
    who = {"a1": [voice(0, 0)], "a2": [voice(0, 5, seconds=600)],
           "m1": [voice(0, 1)], "m2": [voice(0, 1)]}
    listen_voices, audio = fake(who)
    _, report = vp.build(PEOPLE, listen_voices, audio)
    assert any("do not sound like one person" in p for p in report.problems)


def test_two_people_whose_references_sound_alike_are_caught():
    who = {"a1": [voice(0, 0)], "a2": [voice(0, 0)], "m1": [voice(0, 0)], "m2": [voice(0, 0)]}
    listen_voices, audio = fake(who)
    _, report = vp.build(PEOPLE, listen_voices, audio)
    assert any("sounds like" in p for p in report.problems)


def test_a_single_window_cannot_be_checked():
    people = [{"slug": "a", "voice": [{"url": "a1", "from": "0:00", "to": "5:00"}]}]
    listen_voices, audio = fake({"a1": [voice(0, 0)]})
    _, report = vp.build(people, listen_voices, audio)
    assert any("cannot be checked" in p for p in report.problems)


def test_saved_references_are_used_only_for_the_same_inputs(tmp_path):
    path = tmp_path / "r.npz"
    vp.save(path, REFS, "fp1")
    back = vp.load(path, "fp1")
    assert set(back) == set(REFS) and np.allclose(back["gabriel-attal"], REFS["gabriel-attal"])
    assert vp.load(path, "fp2") is None
    assert vp.load(tmp_path / "missing.npz", "fp1") is None


def test_saved_references_are_readable_by_their_owner_only(tmp_path):
    path = tmp_path / "voices" / "r.npz"
    vp.save(path, REFS, "fp1")
    assert path.stat().st_mode & 0o077 == 0
