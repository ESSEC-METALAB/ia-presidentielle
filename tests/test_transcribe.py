from datetime import date

import numpy as np
import pytest

from observatoire import transcribe
from observatoire import voiceprint as vp
from observatoire.schema import Lead, Tier
from observatoire.store import Store
from observatoire.transcribe import Turn, to_document
from observatoire.voiceprint import Voice

DIM = 8


def axis(i, n=10):
    x = np.zeros((n, DIM))
    x[:, i] = 1.0
    return x


REFS = {"gabriel-attal": axis(0, 1)[0], "jean-luc-melenchon": axis(1, 1)[0]}
PEOPLE = [{"slug": "gabriel-attal"}, {"slug": "jean-luc-melenchon"}]

# A one-on-one interview: speaker 0 asks, speaker 1 is the guest.
INTERVIEW = [
    Turn(0.0, 20.0, 0, "Bonjour, vous êtes candidat, que proposez-vous ?"),
    Turn(20.0, 70.0, 1, "Nous investirons dans l'intelligence artificielle française."),
    Turn(70.0, 80.0, 0, "Avec quel argent ?"),
    Turn(80.0, 120.0, 1, "Avec des data centers sur notre sol."),
]
JOURNALIST = Voice(speaker=0, seconds=30.0, chunks=axis(5))
ATTAL = Voice(speaker=1, seconds=90.0, chunks=axis(0))


def lead(title="Les 4 vérités - Gabriel Attal", person="gabriel-attal", **over):
    base = dict(person=person, source_id="shared:video:0d387a2e", title=title,
                url="https://www.youtube.com/watch?v=x1", publisher="Télématin",
                date=date(2026, 10, 23))
    return Lead(**{**base, **over})


# --- the document --------------------------------------------------------------

def test_only_the_attributed_voice_reaches_the_document():
    """The journalist's questions must not become the candidate's words."""
    doc = to_document(lead(), INTERVIEW, {1})
    assert "Avec quel argent" not in doc.text
    assert [c.t for c in doc.cues] == [20, 80]
    assert doc.text.startswith("Nous investirons")


def test_a_candidate_split_across_voices_is_one_document():
    said = [*INTERVIEW, Turn(130.0, 150.0, 2, "Et la souveraineté numérique.")]
    doc = to_document(lead(), said, {1, 2})
    assert [c.t for c in doc.cues] == [20, 80, 130]


def test_a_broadcast_candidate_is_tier_one_but_unconfirmed():
    """Whose words, not who hosts — and a comparison, not a record, named the speaker."""
    doc = to_document(lead(), INTERVIEW, {1})
    assert doc.tier == Tier.OWN_WORDS and doc.tier_confirmed is False
    assert (doc.kind, doc.person, doc.url) == ("video", "gabriel-attal", lead().url)


# --- the stage -----------------------------------------------------------------

@pytest.fixture
def stage(tmp_path, monkeypatch):
    """A store, with every download and model stubbed. The interview's guest is Attal."""
    store = Store(tmp_path / "t.db")
    calls = {"audio": 0}
    heard = {"said": INTERVIEW, "voices": [JOURNALIST, ATTAL]}

    def fake_audio(url):
        calls["audio"] += 1
        return None

    monkeypatch.setattr(transcribe, "captions", lambda url: [(0, "on parle d'intelligence artificielle")])
    monkeypatch.setattr(transcribe, "audio", fake_audio)
    monkeypatch.setattr(transcribe, "listen", lambda samples, cache, asr: (heard["said"], heard["voices"]))
    monkeypatch.setattr(transcribe, "references", lambda people, cache, voices: (REFS, None))
    return store, calls, tmp_path, heard


def test_a_lead_whose_candidate_is_heard_becomes_a_document_once(stage):
    store, calls, tmp, _ = stage
    store.add_lead(lead())
    first = transcribe.run(store, PEOPLE, tmp)
    second = transcribe.run(store, PEOPLE, tmp)
    assert (first.examined, first.promoted) == (1, 1)
    assert second.examined == 0 and calls["audio"] == 1
    assert [d.person for d in store.documents()] == ["gabriel-attal"]


def test_a_title_naming_the_candidate_is_not_enough(stage):
    """The old rule's failure: an editorialist on Mélenchon, attributed to Mélenchon."""
    store, _, tmp, _ = stage
    store.add_lead(lead(title="Édito : Jean-Luc Mélenchon", person="jean-luc-melenchon"))
    report = transcribe.run(store, PEOPLE, tmp)
    assert report.skipped["the candidate's voice is not heard"] == 1
    assert store.documents() == []


def test_two_candidates_in_one_video_are_heard_once_and_judged_apart(stage):
    store, calls, tmp, heard = stage
    heard["said"] = [*INTERVIEW, Turn(130.0, 190.0, 2, "L'intelligence artificielle doit être publique.")]
    heard["voices"] = [JOURNALIST, ATTAL, Voice(speaker=2, seconds=60.0, chunks=axis(1))]
    store.add_lead(lead(title="Duel Attal - Mélenchon"))
    store.add_lead(lead(title="Duel Attal - Mélenchon", person="jean-luc-melenchon"))
    report = transcribe.run(store, PEOPLE, tmp)
    assert calls["audio"] == 1 and report.examined == 2
    assert sorted(d.person for d in store.documents()) == ["gabriel-attal", "jean-luc-melenchon"]


def test_a_candidate_without_a_reference_stays_a_lead(stage):
    store, calls, tmp, _ = stage
    store.add_lead(lead(person="olivier-faure"))
    report = transcribe.run(store, PEOPLE, tmp)
    assert report.skipped["no voice reference for this candidate"] == 1 and calls["audio"] == 0


def test_references_that_fail_their_checks_stop_the_stage(stage, monkeypatch):
    """Judging against a bad reference would mark leads done for good."""
    store, calls, tmp, _ = stage
    bad = vp.ReferenceReport({}, {}, {}, ["gabriel-attal: reference windows do not sound like one person"])
    monkeypatch.setattr(transcribe, "references", lambda people, cache, voices: (REFS, bad))
    store.add_lead(lead())
    report = transcribe.run(store, PEOPLE, tmp)
    assert "references" in report.errors and report.examined == 0 and calls["audio"] == 0
    monkeypatch.setattr(transcribe, "references", lambda people, cache, voices: (REFS, None))
    assert transcribe.run(store, PEOPLE, tmp).examined == 1


def test_a_better_model_examines_the_same_lead_again(stage, monkeypatch):
    store, _, tmp, _ = stage
    monkeypatch.setitem(transcribe.ASR, "small", transcribe.ASR["tiny"])
    store.add_lead(lead())
    transcribe.run(store, PEOPLE, tmp, asr="tiny")
    assert transcribe.run(store, PEOPLE, tmp, asr="small").examined == 1


def test_captions_without_ai_cost_no_audio(stage, monkeypatch):
    store, calls, tmp, _ = stage
    monkeypatch.setattr(transcribe, "captions", lambda url: [(0, "les retraites et le budget")])
    store.add_lead(lead())
    assert transcribe.run(store, PEOPLE, tmp).skipped["captions do not mention AI"] == 1
    assert calls["audio"] == 0


def test_a_failed_download_is_retried_tomorrow(stage, monkeypatch):
    store, _, tmp, _ = stage

    def blocked(url):
        raise RuntimeError("yt-dlp exited 1: HTTP Error 403: Forbidden")

    monkeypatch.setattr(transcribe, "audio", blocked)
    store.add_lead(lead())
    assert "403" in transcribe.run(store, PEOPLE, tmp).errors[lead().url]
    assert transcribe.run(store, PEOPLE, tmp).examined == 1


def test_a_text_lead_is_not_a_video(stage):
    store, _, tmp, _ = stage
    store.add_lead(lead(source_id="shared:rss:1a2b3c4d"))
    assert transcribe.run(store, PEOPLE, tmp).examined == 0


# --- references on disk ----------------------------------------------------------

def test_references_are_rebuilt_only_when_their_inputs_change(tmp_path, monkeypatch):
    people = [{"slug": s, "voice": [{"url": f"{s}{i}", "from": "0:00", "to": "5:00"} for i in (1, 2)]}
              for s in ("gabriel-attal", "jean-luc-melenchon")]
    built = {"n": 0}
    who = {"gabriel-attal": 0, "jean-luc-melenchon": 1}

    def fake_embed(samples, segments, cache):
        built["n"] += 1
        return [Voice(speaker=0, seconds=200.0, chunks=axis(who[samples[:-1]]))]

    monkeypatch.setattr(transcribe, "separate", lambda samples, cache: [])
    monkeypatch.setattr(transcribe, "embed", fake_embed)
    audio = lambda url, start, end: url  # noqa: E731
    refs, report = transcribe.references(people, tmp_path, tmp_path / "voices", audio=audio)
    assert report is not None and report.problems == [] and built["n"] == 4
    again, cached = transcribe.references(people, tmp_path, tmp_path / "voices", audio=audio)
    assert cached is None and built["n"] == 4 and set(again) == set(refs)
    people[0]["voice"][0]["to"] = "5:01"
    transcribe.references(people, tmp_path, tmp_path / "voices", audio=audio)
    assert built["n"] == 8


# --- the models ----------------------------------------------------------------

def test_a_model_that_does_not_match_its_pin_is_refused(tmp_path, monkeypatch):
    import httpx

    monkeypatch.setattr(httpx, "get", lambda *a, **k: httpx.Response(
        200, content=b"not the model", request=httpx.Request("GET", a[0])))
    with pytest.raises(RuntimeError, match="sha256"):
        transcribe.fetch_model(transcribe.EMBEDDING, tmp_path)
    assert not (tmp_path / transcribe.EMBEDDING.name).exists()


def test_chunks_cover_each_segment_without_crossing_speakers():
    pieces = transcribe.chunks([(0.0, 20.0, 0), (20.0, 21.0, 1), (21.0, 25.0, 2)])
    assert pieces == [(0.0, 8.0, 0), (8.0, 16.0, 0), (16.0, 20.0, 0), (21.0, 25.0, 2)]
