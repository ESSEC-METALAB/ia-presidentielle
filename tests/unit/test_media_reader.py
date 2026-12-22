"""The media channel reader, on fictional API and Apify answers, a fake diarizer and namer."""

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx

from observatoire.adapters.llm.voxtral_diarizer import VoxtralDiarizer, merged
from observatoire.adapters.sources.apify_client import ApifyClient
from observatoire.adapters.sources.media_reader import (
    AudioRuns,
    Hearing,
    HearingCache,
    MediaReader,
    audio_wait_seconds,
    checked,
    parts,
    words_of,
)
from observatoire.adapters.sources.youtube_reader import SetAside, VideoLedger, YoutubeApi
from observatoire.adapters.sources.youtube_reader import _video as as_video
from observatoire.config.registry import MediaChannel, MediaSettings, media_sources
from observatoire.domain.errors import AnnotationUnavailableError
from observatoire.domain.models import Source, VoiceCheck, VoiceName, VoiceTurn
from support import FrozenClock, candidate

QUESTION = "Bonjour Camille Exemple, merci d'être avec nous. Que proposez-vous sur l'IA ?"
ANSWER = "Je propose une autorité de contrôle de l'intelligence artificielle " * 20
AUDIO = b"ID3" + b"\x00" * 1000


def _source(cid: str = "camille-exemple") -> Source:
    people = [candidate(), candidate("dominique-autre", "Dominique Autre")]
    settings = MediaSettings(
        channels=(
            MediaChannel(id="tele", name="Télé", channel="UC" + "t" * 22, url="https://tele.test"),
        )
    )
    return next(s for s in media_sources(settings, people) if s.candidate_id == cid)


def _video(vid: str, title: str, minutes: int = 18, day: str = "2026-10-20") -> dict[str, Any]:
    return {
        "id": vid,
        "snippet": {
            "title": title,
            "description": "",
            "publishedAt": f"{day}T08:00:00Z",
            "liveBroadcastContent": "none",
        },
        "contentDetails": {"duration": f"PT{minutes}M"},
    }


class _Diarizer:
    def __init__(self) -> None:
        self.calls = 0

    def diarize(self, audio: bytes, filename: str) -> list[VoiceTurn]:
        self.calls += 1
        return [
            VoiceTurn(speaker="speaker_1", start=0, end=5, text=QUESTION),
            VoiceTurn(speaker="speaker_2", start=5, end=300, text=ANSWER),
        ]


class _Namer:
    """speaker_1 is the journalist; speaker_2 is `who`."""

    def __init__(
        self, who: str = "camille-exemple", error: bool = False, confirmed: bool = True
    ) -> None:
        self.who = who
        self.error = error
        self.confirmed = confirmed
        self.calls = 0
        self.checked: list[str] = []

    def confirm(self, heading: str, candidate: str, words: str) -> VoiceCheck:
        self.checked.append(candidate)
        return VoiceCheck(confirmed=self.confirmed, reason="un manifestant, pas le candidat")

    def name(
        self, heading: str, turns: Sequence[VoiceTurn], candidates: Mapping[str, str]
    ) -> list[VoiceName]:
        self.calls += 1
        if self.error:
            raise AnnotationUnavailableError("mistral: HTTP 500")
        speaker = turns[-1].speaker
        return [
            VoiceName(speaker_id=turns[0].speaker, who="journalist", sure=True, evidence="Bonjour"),
            VoiceName(
                speaker_id=speaker, who=self.who, sure=True, evidence="Bonjour Camille Exemple"
            ),
        ]


def _api(request: httpx.Request, videos: list[dict[str, Any]]) -> httpx.Response:
    if "playlistItems" in str(request.url):
        items = [
            {
                "contentDetails": {
                    "videoId": v["id"],
                    "videoPublishedAt": v["snippet"]["publishedAt"],
                }
            }
            for v in videos
        ]
        return httpx.Response(200, json={"items": items})
    wanted = request.url.params["id"].split(",")
    return httpx.Response(200, json={"items": [v for v in videos if v["id"] in wanted]})


def _reader(
    videos: list[dict[str, Any]],
    *,
    asked: list[str] | None = None,
    diarizer: _Diarizer | None = None,
    namer: _Namer | None = None,
    stored: dict[str, list[str]] | None = None,
    ledger: VideoLedger | None = None,
    set_aside: SetAside | None = None,
    cache: HearingCache | None = None,
    runs: AudioRuns | None = None,
    statuses: dict[str, str] | None = None,
) -> MediaReader:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.googleapis.com":
            return _api(request, videos)
        url = str(request.url)
        if asked is not None:
            asked.append(url)
        if request.method == "POST":
            return httpx.Response(
                201, json={"data": {"id": "run1", "status": "READY", "defaultDatasetId": "ds1"}}
            )
        if "/actor-runs/" in url:
            run = request.url.path.rsplit("/", 1)[-1]
            status = (statuses or {}).get(run, "SUCCEEDED")
            return httpx.Response(
                200, json={"data": {"id": run, "status": status, "defaultDatasetId": "ds1"}}
            )
        if "/datasets/" in url:
            return httpx.Response(
                200, json=[{"downloadUrl": "https://api.apify.test/records/a.mp3"}]
            )
        return httpx.Response(200, content=AUDIO)

    http = httpx.Client(transport=httpx.MockTransport(handle))
    return MediaReader(
        YoutubeApi(http, "key"),
        ApifyClient(http, "secret", max_charge_usd=0.5, timeout_seconds=60),
        FrozenClock(),
        speakers={"camille-exemple": "Camille Exemple (Parti Exemple)"},
        daily_max_items=3,
        lookback_days=None,
        min_minutes=8,
        keep_titles=(r"\binvit[ée]", r"\bdiscours\b", r"\bd[ée]bat"),
        any_title_minutes=15,
        skip_titles=(r"\b[ée]dito",),
        group_titles=(r"\bles candidats\b",),
        stored_texts=stored,
        diarizer=_Diarizer() if diarizer is None else diarizer,
        namer=_Namer() if namer is None else namer,
        set_aside=set_aside,
        ledger=ledger,
        cache=cache,
        runs=runs,
        retry_seconds=0,
    )


def test_only_the_candidates_voice_is_kept() -> None:
    reader = _reader([_video("aaaaaaaaaaa", "Camille Exemple invitée de la matinale")])

    (document,) = reader.fetch(_source(), since=None)

    assert "merci d'être avec nous" not in document.text
    assert document.text.startswith("Je propose une autorité")
    assert document.candidate_id == "camille-exemple"
    assert document.url == "https://www.youtube.com/watch?v=aaaaaaaaaaa"


def test_the_free_filters() -> None:
    videos = [
        _video("aaaaaaaaaaa", "Camille Exemple invitée de la matinale"),
        _video("bbbbbbbbbbb", "L'édito : Camille Exemple invitée partout"),
        _video("ccccccccccc", "Un invité parle de tout"),
        _video("ddddddddddd", "Camille Exemple en reportage", minutes=10),
        _video("ggggggggggg", "« Il faut agir », assure Camille Exemple", minutes=30),
        _video("hhhhhhhhhhh", "Les candidats face à la presse présidentielle", minutes=180),
        _video("eeeeeeeeeee", "Camille Exemple invitée", minutes=3),
        _video("fffffffffff", "Débat : Camille Exemple face à Dominique Autre"),
    ]

    reasons = {s.video.id: s.reason for s in _reader(videos).screen(_source(), since=None)}

    assert reasons == {
        "aaaaaaaaaaa": None,
        "bbbbbbbbbbb": "édito, chronique ou analyse",
        "ccccccccccc": "ne nomme pas le candidat",
        "ddddddddddd": "n'annonce ni interview, ni discours, ni débat",
        "eeeeeeeeeee": "moins de 8 min",
        "fffffffffff": None,
        "ggggggggggg": None,
        "hhhhhhhhhhh": None,
    }


def test_a_debate_is_heard_once_and_each_candidate_gets_their_voice(tmp_path: Path) -> None:
    cache = HearingCache(tmp_path / "hearings")
    diarizer = _Diarizer()
    debate = [_video("aaaaaaaaaaa", "Débat : Camille Exemple face à Dominique Autre")]
    first = _reader(debate, diarizer=diarizer, cache=cache).fetch(_source(), since=None)
    asked: list[str] = []

    second = _reader(debate, asked=asked, diarizer=diarizer, cache=cache).fetch(
        _source("dominique-autre"), since=None
    )

    assert len(first) == 1
    assert second == []  # the namer gave no voice to Dominique Autre
    assert diarizer.calls == 1
    assert asked == []


def test_a_voice_named_on_evidence_not_in_the_transcript_is_unsure() -> None:
    turns = [
        VoiceTurn(speaker="s1", start=0, end=9, text="Bonjour Camille Exemple."),
        VoiceTurn(speaker="s2", start=9, end=20, text="Merci de me recevoir."),
    ]
    names = [
        VoiceName(speaker_id="s1", who="camille-exemple", sure=True, evidence="Bonsoir madame"),
        VoiceName(speaker_id="s2", who="dominique-autre", sure=True, evidence="Bonjour Camille"),
    ]

    assert [n.sure for n in checked(names, turns)] == [False, True]


def test_a_name_said_elsewhere_in_the_programme_is_no_evidence_for_a_voice() -> None:
    turns = [
        VoiceTurn(speaker="s1", start=0, end=9, text="Camille Exemple propose une taxe."),
        VoiceTurn(speaker="s3", start=9, end=20, text="Je ne suis pas d'accord."),
        VoiceTurn(speaker="s1", start=20, end=30, text="Passons à l'invité suivant."),
        VoiceTurn(speaker="s2", start=30, end=40, text="Bonsoir à tous."),
    ]
    names = [
        VoiceName(speaker_id="s2", who="camille-exemple", sure=True, evidence="Camille Exemple"),
    ]

    assert not checked(names, turns)[0].sure


def test_a_voice_can_be_named_by_the_turn_just_before_it_or_its_own() -> None:
    turns = [
        VoiceTurn(speaker="s1", start=0, end=9, text="Camille Exemple, bonsoir."),
        VoiceTurn(speaker="s2", start=9, end=20, text="Bonsoir."),
        VoiceTurn(speaker="s3", start=20, end=30, text="Moi, Dominique Autre, je pense que…"),
    ]
    names = [
        VoiceName(speaker_id="s2", who="camille-exemple", sure=True, evidence="Camille Exemple"),
        VoiceName(speaker_id="s3", who="dominique-autre", sure=True, evidence="Dominique Autre"),
    ]

    assert [n.sure for n in checked(names, turns)] == [True, True]


def test_one_candidate_on_two_sure_voices_is_unsure() -> None:
    turns = [VoiceTurn(speaker="s1", start=0, end=9, text="Bonjour Camille Exemple.")]
    names = [
        VoiceName(speaker_id=s, who="camille-exemple", sure=True, evidence="Camille Exemple")
        for s in ("s1", "s2")
    ]

    assert not any(n.sure for n in checked(names, turns))


def test_a_candidate_not_recognised_is_set_aside_for_them_only(tmp_path: Path) -> None:
    store = tmp_path / "set-aside.json"
    reader = _reader(
        [_video("aaaaaaaaaaa", "Camille Exemple invitée")],
        namer=_Namer(who="other"),
        set_aside=SetAside(store),
    )

    assert reader.fetch(_source(), since=None) == []
    assert json.loads(store.read_text(encoding="utf-8")) == {
        "camille-exemple:aaaaaaaaaaa": "le candidat n'y est pas reconnu"
    }


def test_words_already_kept_elsewhere_are_set_aside(tmp_path: Path) -> None:
    store = tmp_path / "set-aside.json"
    reader = _reader(
        [_video("aaaaaaaaaaa", "Le discours de Camille Exemple")],
        stored={"camille-exemple": [ANSWER]},
        set_aside=SetAside(store),
    )

    assert reader.fetch(_source(), since=None) == []
    assert (
        "déjà dans le registre"
        in json.loads(store.read_text(encoding="utf-8"))["camille-exemple:aaaaaaaaaaa"]
    )


def test_a_failed_naming_keeps_nothing_and_remembers_nothing(tmp_path: Path) -> None:
    store, cache = tmp_path / "set-aside.json", HearingCache(tmp_path / "hearings")
    reader = _reader(
        [_video("aaaaaaaaaaa", "Camille Exemple invitée")],
        namer=_Namer(error=True),
        set_aside=SetAside(store),
        cache=cache,
    )

    assert reader.fetch(_source(), since=None) == []
    assert not store.exists()
    assert cache.get("aaaaaaaaaaa") is None


def test_the_same_programme_on_another_channel_is_not_paid_for_twice(tmp_path: Path) -> None:
    ledger = VideoLedger(tmp_path / "ledger.json")
    _reader([_video("aaaaaaaaaaa", "Camille Exemple invitée")], ledger=ledger).fetch(
        _source(), since=None
    )
    asked: list[str] = []
    simulcast = _video("bbbbbbbbbbb", "La grande interview : Camille Exemple invitée")

    again = _reader([simulcast], asked=asked, ledger=VideoLedger(tmp_path / "ledger.json")).fetch(
        _source(), since=None
    )

    assert again == []
    assert asked == []


def test_without_a_diarizer_nothing_is_downloaded() -> None:
    asked: list[str] = []
    reader = _reader([_video("aaaaaaaaaaa", "Camille Exemple invitée")], asked=asked)
    reader._diarizer = None

    assert reader.fetch(_source(), since=None) == []
    assert asked == []


def test_each_part_of_a_long_recording_keeps_its_own_voices(tmp_path: Path) -> None:
    cache = HearingCache(tmp_path / "hearings")
    reader = _reader([_video("aaaaaaaaaaa", "Camille Exemple invitée", minutes=60)], cache=cache)

    (document,) = reader.fetch(_source(), since=None)
    hearing = cache.get("aaaaaaaaaaa")

    assert hearing is not None
    assert {t.speaker for t in hearing.turns} == {
        f"p{k}:speaker_{i}" for k in range(3) for i in (1, 2)
    }
    assert document.text.count("Je propose") == 60


def test_a_long_recording_is_heard_in_parts() -> None:
    assert len(parts(b"x" * 1000, 60 * 60)) == 3
    assert parts(b"x" * 10, 20 * 60) == [b"x" * 10]


def test_voxtral_segments_of_one_voice_make_one_turn() -> None:
    turns = merged(
        [
            {"speaker_id": "speaker_1", "start": 0, "end": 1, "text": " Bonjour."},
            {"speaker_id": "speaker_1", "start": 1, "end": 2, "text": " Merci."},
            {"speaker_id": "speaker_2", "start": 2, "end": 3, "text": " Bonjour."},
        ]
    )

    assert [(t.speaker, t.text) for t in turns] == [
        ("speaker_1", "Bonjour. Merci."),
        ("speaker_2", "Bonjour."),
    ]


def test_words_of_a_hearing() -> None:
    hearing = Hearing(
        turns=(
            VoiceTurn(speaker="a", start=0, end=1, text="Question ?"),
            VoiceTurn(speaker="b", start=1, end=2, text="Réponse."),
        ),
        names=(VoiceName(speaker_id="b", who="camille-exemple", sure=True, evidence="x"),),
    )

    assert words_of(hearing, "camille-exemple") == "Réponse."
    assert words_of(hearing, "dominique-autre") == ""


def test_each_channel_becomes_one_source_per_candidate_on_the_register() -> None:
    settings = MediaSettings(
        channels=(
            MediaChannel(id="tele", name="Télé", channel="UC" + "t" * 22, url="https://tele.test"),
        )
    )

    sources = media_sources(
        settings, [candidate(), candidate("dominique-autre", "Dominique Autre")]
    )

    assert [s.id for s in sources] == ["camille-exemple/media/tele", "dominique-autre/media/tele"]


def test_voxtral_is_retried_on_a_passing_error() -> None:
    answers = iter(
        [
            httpx.Response(504),
            httpx.Response(
                200,
                json={
                    "segments": [
                        {"speaker_id": "speaker_1", "start": 0, "end": 1, "text": "Bonjour."}
                    ]
                },
            ),
        ]
    )
    http = httpx.Client(transport=httpx.MockTransport(lambda request: next(answers)))

    turns = VoxtralDiarizer(http, api_key="k", retry_seconds=0).diarize(AUDIO, "a.mp3")

    assert [t.text for t in turns] == ["Bonjour."]


def test_the_editorial_words_count_in_the_title_only() -> None:
    video = _video("aaaaaaaaaaa", "Camille Exemple invitée")
    video["snippet"]["description"] = "Le meilleur de l'info et de l'édito, sur la chaîne."

    (screened,) = _reader([video]).screen(_source(), since=None)

    assert screened.reason is None


def test_a_video_heard_is_kept_for_every_candidate_recognised_in_it(tmp_path: Path) -> None:
    cache = HearingCache(tmp_path / "hearings")
    cache.put(
        "aaaaaaaaaaa",
        Hearing(
            turns=(VoiceTurn(speaker="p0:s2", start=0, end=300, text=ANSWER),),
            names=(VoiceName(speaker_id="p0:s2", who="dominique-autre", sure=True, evidence="x"),),
        ),
    )
    video = [_video("aaaaaaaaaaa", "Le Grand Débat avec C. Exemple et D. Autre")]
    asked: list[str] = []

    (document,) = _reader(video, asked=asked, cache=cache).fetch(
        _source("dominique-autre"), since=None
    )
    mine = _reader(video, cache=cache).screen(_source(), since=None)

    assert document.candidate_id == "dominique-autre"
    assert asked == []
    assert mine[0].reason == "ne nomme pas le candidat"


def test_a_later_part_is_named_with_the_programmes_opening() -> None:
    class _Seen(_Namer):
        def __init__(self) -> None:
            super().__init__()
            self.headings: list[str] = []

        def name(self, heading, turns, candidates):  # type: ignore[no-untyped-def]
            self.headings.append(heading)
            return super().name(heading, turns, candidates)

    namer = _Seen()
    _reader([_video("aaaaaaaaaaa", "Débat : Camille Exemple", minutes=40)], namer=namer).fetch(
        _source(), since=None
    )

    assert len(namer.headings) == 2
    assert "part 2" in namer.headings[1]
    assert "Camille Exemple (Parti Exemple)" in namer.headings[1]
    assert "Bonjour Camille Exemple" in namer.headings[1]


def test_a_run_hears_no_more_videos_than_its_budget(tmp_path: Path) -> None:
    diarizer = _Diarizer()
    videos = [_video(f"{i:011d}", f"Camille Exemple invitée {i}") for i in range(3)]
    reader = _reader(videos, diarizer=diarizer, cache=HearingCache(tmp_path / "h"))
    reader._budget = 1

    documents = reader.fetch(_source(), since=None)

    assert len(documents) == 1
    assert diarizer.calls == 1


def test_debates_are_heard_first() -> None:
    reader = _reader([])
    titles = [
        "« Il faut agir », dit Camille Exemple",
        "Camille Exemple invitée",
        "Débat : Camille Exemple",
    ]
    videos = [_video(f"{i:011d}", t) for i, t in enumerate(titles)]

    ranked = sorted((as_video(v) for v in videos), key=reader.rank)

    assert [v.title for v in ranked] == [titles[2], titles[1], titles[0]]


def test_hear_says_who_was_recognised() -> None:
    reader = _reader([])

    assert reader.hear(_source(), as_video(_video("aaaaaaaaaaa", "Camille Exemple invitée"))) == [
        "camille-exemple"
    ]


def test_an_audio_run_already_started_is_not_paid_twice(tmp_path: Path) -> None:
    runs = AudioRuns(tmp_path / "runs.json")
    runs.put("aaaaaaaaaaa", "earlier")
    asked: list[str] = []
    video = [_video("aaaaaaaaaaa", "Camille Exemple invitée")]

    (document,) = _reader(video, asked=asked, runs=runs).fetch(_source(), since=None)

    assert document.candidate_id == "camille-exemple"
    assert not [u for u in asked if "/acts/" in u]
    assert any("/actor-runs/earlier" in u for u in asked)


def test_a_failed_audio_run_is_started_again(tmp_path: Path) -> None:
    runs = AudioRuns(tmp_path / "runs.json")
    runs.put("aaaaaaaaaaa", "earlier")
    video = [_video("aaaaaaaaaaa", "Camille Exemple invitée")]

    _reader(video, runs=runs, statuses={"earlier": "TIMED-OUT"}).fetch(_source(), since=None)

    assert runs.get("aaaaaaaaaaa") == "run1"


def test_a_long_video_may_take_longer_at_apify() -> None:
    assert audio_wait_seconds(30 * 60) == 3000
    assert audio_wait_seconds(3 * 3600) == 9000


def test_a_video_another_process_is_hearing_is_left_to_it(tmp_path: Path) -> None:
    cache = HearingCache(tmp_path / "hearings")
    assert cache.claim("aaaaaaaaaaa")
    diarizer = _Diarizer()
    video = [_video("aaaaaaaaaaa", "Camille Exemple invitée")]

    assert _reader(video, diarizer=diarizer, cache=cache).fetch(_source(), since=None) == []
    assert diarizer.calls == 0
    cache.release("aaaaaaaaaaa")
    assert len(_reader(video, diarizer=diarizer, cache=cache).fetch(_source(), since=None)) == 1


def test_a_refused_apify_start_waits_for_a_slot() -> None:
    answers = iter(
        [
            httpx.Response(402, json={"error": {"type": "actor-concurrent-runs-limit"}}),
            httpx.Response(201, json={"data": {"id": "run9"}}),
        ]
    )
    http = httpx.Client(transport=httpx.MockTransport(lambda request: next(answers)))
    apify = ApifyClient(
        http, "secret", max_charge_usd=0.5, timeout_seconds=60, start_retry_seconds=0
    )

    assert apify.start("a/b", {}, label="x", timeout_seconds=60) == "run9"


def test_a_montage_heard_before_is_not_kept(tmp_path: Path) -> None:
    cache = HearingCache(tmp_path / "hearings")
    cache.put(
        "aaaaaaaaaaa",
        Hearing(
            turns=(VoiceTurn(speaker="p0:s2", start=0, end=300, text=ANSWER),),
            names=(VoiceName(speaker_id="p0:s2", who="camille-exemple", sure=True, evidence="x"),),
        ),
    )
    video = [_video("aaaaaaaaaaa", "Camille Exemple : l'édito du jour")]

    (screened,) = _reader(video, cache=cache).screen(_source(), since=None)

    assert screened.reason == "édito, chronique ou analyse"


def test_words_given_to_a_candidate_are_read_again_before_they_are_kept() -> None:
    namer = _Namer()

    (document,) = _reader([_video("aaaaaaaaaaa", "Camille Exemple invitée")], namer=namer).fetch(
        _source(), since=None
    )

    assert document.candidate_id == "camille-exemple"
    assert namer.checked == ["Camille Exemple (Parti Exemple)"]


def test_words_the_second_reading_refuses_are_set_aside(tmp_path: Path) -> None:
    store = SetAside(tmp_path / "aside.json")
    namer = _Namer(confirmed=False)
    video = [_video("aaaaaaaaaaa", "Camille Exemple invitée")]

    documents = _reader(video, namer=namer, set_aside=store).fetch(_source(), since=None)
    (screened,) = _reader(video, set_aside=SetAside(tmp_path / "aside.json")).screen(
        _source(), since=None
    )

    assert documents == []
    assert screened.reason == "déjà écartée"
