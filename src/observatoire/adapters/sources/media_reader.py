"""SourceReader for a candidate on a media's YouTube channel: their interviews, speeches
and debates.

A media channel is read for every candidate on the register (config/sources.yaml,
`media`, expanded into one source per candidate and channel). Its listing is read once
per run, whatever the number of candidates. A video is kept for a candidate when its
title names them, or announces several candidates without naming them ("les candidats
face à la presse", `group_titles`), and announces an interview, a speech or a debate; a
title announcing an editorial, a chronicle or an analysis is left out. A video already
heard is kept for every candidate whose voice was recognised in it, whatever its title
says ("M. Le Pen", a name left out): it is not heard again.

Captions never say who is speaking, so each kept video is heard, once whatever the
number of candidates it names:
1. its audio is downloaded through Apify (YouTube blocks the server);
2. Mistral's Voxtral splits it into anonymous voices (`Diarizer`);
3. Mistral reads what each voice says, with the video's title and description, and
   names it: a candidate, a journalist, someone else (`VoiceNamer`). A voice is a
   candidate's only when the model is sure and quotes evidence that code finds in the
   transcript. A journalist's question never reaches the register; in a debate, each
   candidate gets their own words.

Measured on 2026-12-09 on six programmes (an interview each of Attal, Le Pen,
Mélenchon and Roussel, an editorial about Le Pen, a debate between Retailleau and a
non-candidate): every voice was named right, including a title that named Mélenchon
over an interview of Roussel. What a video gave is kept on disk (`Hearing`), so that no
video is downloaded or heard twice.

Redundancy is removed at three points:
1. before paying: a video of the same candidate, the same day or the next, of about the
   same length as one already transcribed, by any reader, is the same programme on
   another channel (`VideoLedger`);
2. after hearing: the candidate's words found, for the most part, in a text of theirs
   already kept (a speech on their own channel, a transcript, the same interview
   elsewhere) are set aside, and remembered with why (`SetAside`);
3. on the register: a quote already shown from another source is not shown again
   (application/build_register.py).
"""

import json
import math
import os
import re
import threading
import time
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

import structlog
from pydantic import BaseModel, ConfigDict

from observatoire.adapters.sources.apify_client import ApifyClient
from observatoire.adapters.sources.documents import make_document
from observatoire.adapters.sources.youtube_reader import (
    Screened,
    SetAside,
    Video,
    VideoLedger,
    YoutubeApi,
    containment,
    start_of,
)
from observatoire.domain.errors import (
    AnnotationUnavailableError,
    MalformedAnnotationError,
    SourceUnavailableError,
)
from observatoire.domain.models import RawDocument, Source, VoiceCheck, VoiceName, VoiceTurn
from observatoire.domain.ports import Clock, Diarizer, VoiceNamer

_log = structlog.get_logger(__name__)

AUDIO_ACTOR = "memo23/youtube-video-downloader"  # 0.02 to 0.04 USD a video, any length
# Voxtral reads at most 60 minutes per request: a longer recording is heard in parts.
PART_MINUTES = 20
# Mistral answered 520 to about one call in three on 2026-12-10: a failed naming loses the
# whole video's hearing, so it is tried six times.
MISTRAL_ATTEMPTS = 6
# Fewer words than this from the candidate: not their interview.
MIN_WORDS = 150
# The candidate's words share this much of their eight-word sequences with a text of
# theirs already kept: the same speech or interview, heard again.
MEDIA_CONTAINMENT = 0.6


class Hearing(BaseModel):
    """What one video gave: its voices' turns and who each voice is."""

    model_config = ConfigDict(frozen=True)

    turns: tuple[VoiceTurn, ...]
    names: tuple[VoiceName, ...]


class HearingCache:
    """One JSON file per video heard, so that it is never downloaded or heard twice."""

    def __init__(self, directory: Path | None) -> None:
        self._dir = directory

    def get(self, vid: str) -> Hearing | None:
        path = self._dir / f"{vid}.json" if self._dir else None
        if path is None or not path.exists():
            return None
        return Hearing.model_validate_json(path.read_text(encoding="utf-8"))

    def ids(self) -> set[str]:
        return (
            {p.stem for p in self._dir.glob("*.json")}
            if self._dir and self._dir.exists()
            else set()
        )

    def claim(self, vid: str) -> bool:
        """True when this process may hear the video now: no other one is hearing it (the
        daily run and a backfill may run together). A claim older than six hours is that
        of a process that died."""
        if self._dir is None:
            return True
        self._dir.mkdir(parents=True, exist_ok=True)
        path = self._dir / f"{vid}.claim"
        if path.exists() and time.time() - path.stat().st_mtime > 6 * 3600:
            path.unlink(missing_ok=True)
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        except FileExistsError:
            return False
        return True

    def release(self, vid: str) -> None:
        if self._dir is not None:
            (self._dir / f"{vid}.claim").unlink(missing_ok=True)

    def put(self, vid: str, hearing: Hearing) -> None:
        if self._dir is None:
            return
        self._dir.mkdir(parents=True, exist_ok=True)
        (self._dir / f"{vid}.json").write_text(hearing.model_dump_json(), encoding="utf-8")


class AudioRuns:
    """The Apify run started for each video's audio, so that a run outlasting our wait is
    picked up later, never paid twice."""

    def __init__(self, path: Path | None) -> None:
        self._path = path
        self._lock = threading.Lock()

    def get(self, vid: str) -> str | None:
        return self._read().get(vid)

    def put(self, vid: str, run_id: str) -> None:
        if self._path is None:
            return
        with self._lock:
            runs = self._read()
            runs[vid] = run_id
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(runs, indent=1), encoding="utf-8")

    def _read(self) -> dict[str, str]:
        if self._path is None or not self._path.exists():
            return {}
        data = json.loads(self._path.read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def audio_wait_seconds(seconds: int) -> int:
    """How long the audio of a video may take at Apify: 30 minutes, plus 40 per hour of
    video (on 2026-12-09, 14 minutes for a 30-minute video, over an hour for 3 hours)."""
    return 1800 + math.ceil(seconds / 3600 * 2400)


class MediaReader:
    def __init__(
        self,
        api: YoutubeApi,
        apify: ApifyClient,
        clock: Clock,
        *,
        speakers: Mapping[str, str],
        daily_max_items: int,
        lookback_days: int | None,
        min_minutes: float,
        keep_titles: Sequence[str],
        any_title_minutes: float = 15,
        skip_titles: Sequence[str] = (),
        group_titles: Sequence[str] = (),
        known: Collection[tuple[str, str]] = (),
        stored_texts: Mapping[str, Sequence[str]] | None = None,
        diarizer: Diarizer | None = None,
        namer: VoiceNamer | None = None,
        set_aside: SetAside | None = None,
        ledger: VideoLedger | None = None,
        cache: HearingCache | None = None,
        runs: AudioRuns | None = None,
        workers: int = 3,
        retry_seconds: float = 5,
        max_new_hearings: int | None = None,
    ) -> None:
        """`speakers`: candidate id -> name and party, as the namer shows them.
        `known`: (candidate id, video id) already stored. `stored_texts`: candidate id ->
        texts of theirs already kept, to recognise a repeat. Without a diarizer and a
        namer, nothing is downloaded: no video is kept unheard. `max_new_hearings`: how
        many videos one run may download and hear, all sources together (None: no limit;
        0: only the videos already heard are read)."""
        self._api = api
        self._apify = apify
        self._clock = clock
        self._speakers = dict(speakers)
        self._daily_max_items = daily_max_items
        self._lookback_days = lookback_days
        self._min_seconds = min_minutes * 60
        self._any_title_seconds = any_title_minutes * 60
        self._keep = re.compile("|".join(keep_titles), re.IGNORECASE)
        self._skip = re.compile("|".join(skip_titles), re.IGNORECASE) if skip_titles else None
        self._group = re.compile("|".join(group_titles), re.IGNORECASE) if group_titles else None
        self._known = set(known)
        self._stored = {k: list(v) for k, v in (stored_texts or {}).items()}
        self._diarizer = diarizer
        self._namer = namer
        self._set_aside = set_aside or SetAside(None)
        self._ledger = ledger or VideoLedger(None)
        self._cache = cache or HearingCache(None)
        self._runs = runs or AudioRuns(None)
        self._workers = workers
        self._retry_seconds = retry_seconds
        self._listings: dict[tuple[str, date | None], list[Video]] = {}
        self._heard = self._cache.ids()
        self._budget = max_new_hearings
        self._lock = threading.Lock()

    def screen(self, source: Source, since: date | None) -> list[Screened]:
        """Every video of the channel in the window, with the free filters' verdict for
        this candidate. Costs nothing; the listing is read once per channel."""
        channel = source.options.get("channel", "")
        if not channel.startswith("UC") or not source.options.get("match"):
            raise SourceUnavailableError(source.url, "options.channel and options.match")
        needed = re.compile(source.options["match"], re.IGNORECASE)
        start = start_of(self._clock, self._lookback_days, since)
        if (channel, start) not in self._listings:
            # A news channel publishes thousands of videos a month: read them all.
            self._listings[(channel, start)] = self._api.uploads(channel, start, limit=50000)
        return [
            Screened(video=video, reason=self._reason(source.candidate_id, video, needed))
            for video in self._listings[(channel, start)]
        ]

    def _reason(self, candidate: str, video: Video, needed: re.Pattern[str]) -> str | None:
        # Heard already, with this candidate's voice in it: theirs, whatever the title.
        if video.id in self._heard and self._recognised(video.id, candidate):
            checks: tuple[tuple[bool, str], ...] = (
                (
                    bool(self._skip and self._skip.search(video.title)),
                    "édito, chronique ou analyse",
                ),
                ((candidate, video.id) in self._known, "déjà collectée"),
                (_aside(candidate, video.id) in self._set_aside, "déjà écartée"),
            )
            return next((reason for failed, reason in checks if failed), None)
        group = bool(self._group and self._group.search(video.title))
        if not needed.search(video.title) and not group:
            return "ne nomme pas le candidat"
        heading = f"{video.title}\n{video.description[:300]}"
        checks = (
            (video.live, "en direct ou annoncée"),
            # The title only: a channel's standing description says "analyse" everywhere.
            (bool(self._skip and self._skip.search(video.title)), "édito, chronique ou analyse"),
            (
                not group
                and video.seconds < self._any_title_seconds
                and not self._keep.search(heading),
                "n'annonce ni interview, ni discours, ni débat",
            ),
            (video.seconds < self._min_seconds, f"moins de {self._min_seconds / 60:g} min"),
            ((candidate, video.id) in self._known, "déjà collectée"),
            (_aside(candidate, video.id) in self._set_aside, "déjà écartée"),
            (video.id in self._heard, "écoutée, le candidat n'y est pas reconnu"),
            (bool(self._ledger.twin(candidate, video)), "même émission déjà transcrite"),
        )
        return next((reason for failed, reason in checks if failed), None)

    def _recognised(self, vid: str, candidate: str) -> bool:
        hearing = self._cache.get(vid)
        return hearing is not None and any(n.who == candidate and n.sure for n in hearing.names)

    def fetch(self, source: Source, since: date | None) -> list[RawDocument]:
        if self._diarizer is None or self._namer is None:
            return []
        limit = source.max_items if self._lookback_days is None else self._daily_max_items
        chosen = self._without_twins(
            source.candidate_id, [s.video for s in self.screen(source, since) if s.reason is None]
        )[:limit]
        if not chosen:
            return []
        with ThreadPoolExecutor(max_workers=self._workers) as pool:
            hearings = list(pool.map(lambda v: self._hearing(source, v), chosen))
        documents = []
        for video, hearing in zip(chosen, hearings, strict=True):
            if hearing is None:
                continue  # not remembered: the next run tries again
            self._ledger.add(source.candidate_id, video)
            text = words_of(hearing, source.candidate_id)
            document = self._keep_one(source, video, text)
            if document is not None:
                documents.append(document)
        return documents

    def rank(self, video: Video) -> tuple[int, int]:
        return priority(video, self._keep, self._group)

    def heard(self, vid: str) -> bool:
        return vid in self._heard

    def hear(self, source: Source, video: Video) -> list[str] | None:
        """Hears one video now (or reads it from the cache): the candidates recognised in
        it, for sure; None when it could not be heard."""
        hearing = self._hearing(source, video)
        if hearing is None:
            return None
        return sorted({n.who for n in hearing.names if n.sure and n.who in self._speakers})

    def _without_twins(self, candidate: str, videos: list[Video]) -> list[Video]:
        """The same programme twice in one listing (a live and its replay): once."""
        ledger = VideoLedger(None)
        out = []
        for video in videos:
            if ledger.twin(candidate, video) is None:
                ledger.add(candidate, video)
                out.append(video)
        return out

    def _keep_one(self, source: Source, video: Video, text: str) -> RawDocument | None:
        aside = _aside(source.candidate_id, video.id)
        if not text:
            self._set_aside.add(aside, "le candidat n'y est pas reconnu")
            return None
        if len(text.split()) < MIN_WORDS:
            self._set_aside.add(aside, f"le candidat y parle peu (moins de {MIN_WORDS} mots)")
            return None
        # A second reading before publication: on 2026-12-10 the namer gave a young
        # protester's words, and a 2017 debate clip, to candidates.
        check = self._confirm(source.candidate_id, video, text)
        if check is None:
            return None  # not remembered: the next run asks again
        if not check.confirmed:
            _log.info("media_voice_refused", video=video.id, candidate=source.candidate_id)
            self._set_aside.add(aside, f"contre-vérification : {check.reason}"[:300])
            return None
        kept = self._stored.setdefault(source.candidate_id, [])
        if any(containment(text, other) >= MEDIA_CONTAINMENT for other in kept):
            self._set_aside.add(aside, "déjà dans le registre (même discours ou interview)")
            return None
        kept.append(text)
        return make_document(
            source,
            url=video.url,
            title=video.title,
            text=text,
            published_on=video.published_on,
            fetched_at=self._clock.now(),
        )

    def _confirm(self, candidate: str, video: Video, text: str) -> VoiceCheck | None:
        """The second reading of a candidate's words; None when Mistral did not answer."""
        assert self._namer is not None
        label = self._speakers.get(candidate, candidate)
        for attempt in range(1, MISTRAL_ATTEMPTS + 1):
            try:
                return self._namer.confirm(_heading(video), label, text)
            except (AnnotationUnavailableError, MalformedAnnotationError) as error:
                _log.warning("media_voice_unchecked", video=video.id, error=str(error))
                if attempt < MISTRAL_ATTEMPTS:
                    time.sleep(self._retry_seconds * attempt)
        return None

    def _hearing(self, source: Source, video: Video) -> Hearing | None:
        """The video heard and its voices named, from the cache or now; None when a step
        failed (nothing is remembered: the next run tries again)."""
        cached = self._cache.get(video.id)
        if cached is not None:
            return cached
        with self._lock:
            if self._budget is not None:
                if self._budget <= 0:
                    return None  # this run's hearings are spent: the next one goes on
                self._budget -= 1
        if not self._cache.claim(video.id):
            return None  # another process is hearing it: the next run reads its result
        try:
            return self._heard_now(source, video)
        finally:
            self._cache.release(video.id)

    def _heard_now(self, source: Source, video: Video) -> Hearing | None:
        try:
            audio = self._audio(source, video)
            turns: list[VoiceTurn] = []
            names: list[VoiceName] = []
            opening = ""
            for k, part in enumerate(parts(audio, video.seconds)):
                assert self._diarizer is not None
                heard = self._diarizer.diarize(part, f"{video.id}-{k}.mp3")
                # A later part of a long debate: who was introduced at the start helps.
                earlier = sorted(
                    {
                        self._speakers.get(n.who, n.who)
                        for n in names
                        if n.sure and n.who in self._speakers
                    }
                )
                named = self._names(video, heard, part=k, opening=opening, earlier=earlier)
                if k == 0:
                    opening = " ".join(f"{t.speaker}: {t.text}" for t in heard)[:3000]
                if named is None:
                    return None
                # Voices are anonymous per part: speaker_1 of one part is not of the next.
                turns += [t.model_copy(update={"speaker": f"p{k}:{t.speaker}"}) for t in heard]
                names += [
                    n.model_copy(update={"speaker_id": f"p{k}:{n.speaker_id}"}) for n in named
                ]
        except SourceUnavailableError as error:
            _log.warning("media_video_unheard", video=video.id, error=str(error))
            return None
        hearing = Hearing(turns=tuple(turns), names=tuple(names))
        self._cache.put(video.id, hearing)
        self._heard.add(video.id)
        _log.info(
            "media_video_heard",
            video=video.id,
            voices={n.speaker_id: n.who for n in names if n.sure},
        )
        return hearing

    def _audio(self, source: Source, video: Video) -> bytes:
        limit = audio_wait_seconds(video.seconds)
        run_id = self._runs.get(video.id)
        if run_id is None or self._apify.status(run_id) not in ("READY", "RUNNING", "SUCCEEDED"):
            run_id = self._apify.start(
                AUDIO_ACTOR,
                {"videoUrls": [video.url], "format": "mp3"},
                label=source.url,
                timeout_seconds=limit,
            )
            self._runs.put(video.id, run_id)
        items = self._apify.wait(run_id, label=source.url, max_wait_seconds=limit + 300)
        url = next((i.get("downloadUrl") for i in items if i.get("downloadUrl")), None)
        if not url:
            raise SourceUnavailableError(source.url, f"no audio for {video.id}")
        return self._apify.download(str(url), label=source.url)

    def _names(
        self,
        video: Video,
        turns: list[VoiceTurn],
        *,
        part: int = 0,
        opening: str = "",
        earlier: Sequence[str] = (),
    ) -> list[VoiceName] | None:
        assert self._namer is not None
        heading = _heading(video)
        if part:
            heading += (
                f"\n\nThis is part {part + 1} of a long programme, heard in 20-minute parts; its"
                " voice labels are new (speaker_1 here is not speaker_1 of part 1)."
                f"\nCandidates recognised in earlier parts: {', '.join(earlier) or 'none'}."
                f"\nOpening of the programme (part 1), where guests are introduced: {opening}"
            )
        for attempt in range(1, MISTRAL_ATTEMPTS + 1):
            try:
                return checked(self._namer.name(heading, turns, self._speakers), turns)
            except (AnnotationUnavailableError, MalformedAnnotationError) as error:
                _log.warning("voice_naming_unavailable", video=video.id, error=str(error))
                if attempt < MISTRAL_ATTEMPTS:
                    time.sleep(self._retry_seconds * attempt)
        return None


def _aside(candidate: str, vid: str) -> str:
    """A media video is set aside for one candidate: a debate may serve another."""
    return f"{candidate}:{vid}"


def parts(audio: bytes, seconds: int) -> list[bytes]:
    """The MP3 in parts Voxtral can read. MP3 frames resynchronise, so a cut between two
    bytes costs at most a few milliseconds of sound."""
    count = max(1, math.ceil(seconds / (PART_MINUTES * 60)))
    size = math.ceil(len(audio) / count)
    return [audio[i : i + size] for i in range(0, len(audio), size)]


def _words(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.lower()))


def checked(names: Sequence[VoiceName], turns: Sequence[VoiceTurn]) -> list[VoiceName]:
    """A candidate stands only on evidence found where it can speak for that voice, and
    on one voice: otherwise the answer becomes unsure.

    Where: the voice's own turns (« je suis Camille Exemple, candidate… ») or the turn
    just before one of them (« Camille Exemple, bonsoir »). A name said anywhere else in
    the programme says only that the person was mentioned, not which voice is theirs."""
    sure = Counter(n.who for n in names if n.sure)
    out = []
    for n in names:
        found = bool(_words(n.evidence)) and _words(n.evidence) in _around(n.speaker_id, turns)
        if n.sure and (not found or sure[n.who] > 1):
            n = n.model_copy(update={"sure": False})
        out.append(n)
    return out


def _around(speaker: str, turns: Sequence[VoiceTurn]) -> str:
    """The voice's turns and the turn before each: where evidence of who it is can be."""
    kept: list[str] = []
    for i, turn in enumerate(turns):
        if turn.speaker != speaker:
            continue
        if i > 0 and turns[i - 1].speaker != speaker:
            kept.append(turns[i - 1].text)
        kept.append(turn.text)
    return _words(" ".join(kept))


def words_of(hearing: Hearing, candidate: str) -> str:
    """The candidate's turns, one paragraph each: the voices named them, for sure."""
    voices = {n.speaker_id for n in hearing.names if n.who == candidate and n.sure}
    return "\n\n".join(t.text for t in hearing.turns if t.speaker in voices)


def _heading(video: Video) -> str:
    return (
        f"Video title: {video.title}\nPublished on: {video.published_on}"
        f"\nDescription: {video.description[:1200]}"
    )


def priority(video: Video, keep: re.Pattern[str], group: re.Pattern[str] | None) -> tuple[int, int]:
    """Which videos to hear first when a run can hear only some: a debate or a programme
    with several candidates, then a title announcing an interview, then the rest; the
    most recent first within each."""
    if (group and group.search(video.title)) or re.search(
        r"d[ée]bat|confrontation|duel", video.title, re.IGNORECASE
    ):
        rank = 0
    elif keep.search(video.title):
        rank = 1
    else:
        rank = 2
    day = video.published_on.toordinal() if video.published_on else 0
    return rank, -day
