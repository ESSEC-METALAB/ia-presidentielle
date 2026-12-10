"""Video leads → documents: audio, speaker turns, and whose turns they are.

Auto-captions carry no speaker labels, so a multi-speaker video stops at a
lead (see ``fetch.fetch_video``). This stage takes those leads further:
download the audio, split it into anonymous voices, transcribe each turn, and
— when a voice matches the lead's candidate's **reference recordings** (see
``voiceprint``) — keep that voice's turns as a document. Everything else stays
a lead.

**No model names anyone.** Speaker separation clusters voices into anonymous
speakers 0, 1, 2. The name comes from comparing each voice with reference
speeches an editor listed under ``voice:`` in ``sources.yaml``, against fixed
thresholds. That keeps the rule that the model never reports provenance.

This replaced a rule that took the dominant voice of a video whose title named
one candidate. On 14 interviews whose title says who speaks it was right 5
times: an editorialist, a pollster and another party's leader were all
attributed to the candidate the title mentioned (``experiments/speaker_id``,
2026-12-07).

The models are local, small, pinned by hash, and chosen on the command line,
so a better one is a new row in a table rather than new code.
"""

from __future__ import annotations

import hashlib
import io
import os
import subprocess
import tarfile
import tempfile
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import numpy as np
import sherpa_onnx

from . import voiceprint
from .fetch import _ytdlp, captions
from .schema import Cue, Document, Lead, Tier
from .store import Store
from .transcript import flatten, mentions_ai
from .voiceprint import Voice

SAMPLE_RATE = voiceprint.SAMPLE_RATE  # what every model below was trained on
# Whisper reads at most 30 seconds at a time; a turn longer than this is cut.
WHISPER_WINDOW_S = 28.0
# Clustering distance for speaker separation with the embedder below. 0.5 and
# 0.6 split a guest into more pieces; 0.7 still kept a host apart from the
# guest he had been merged with at the production setting (2026-12-07).
CLUSTER_THRESHOLD = 0.7


@dataclass(frozen=True)
class Model:
    url: str
    sha256: str

    @property
    def name(self) -> str:
        return self.url.rsplit("/", 1)[1].removesuffix(".tar.bz2")


_RELEASES = "https://github.com/k2-fsa/sherpa-onnx/releases/download"
# Pinned by hash: a model is part of how a quote was heard, so changing one is a
# reviewed change, not a URL that moved. To try a larger Whisper, add its row;
# the files inside every sherpa-onnx Whisper archive follow the same naming.
ASR = {
    "tiny": Model(f"{_RELEASES}/asr-models/sherpa-onnx-whisper-tiny.tar.bz2",
                  "c46116994e539aa165266d96b325252728429c12535eb9d8b6a2b10f129e66b1"),
}
SEGMENTATION = Model(
    f"{_RELEASES}/speaker-segmentation-models/sherpa-onnx-pyannote-segmentation-3-0.tar.bz2",
    "24615ee884c897d9d2ba09bb4d30da6bb1b15e685065962db5b02e76e4996488")
# 3D-Speaker ERes2Net (Apache-2.0), trained on VoxCeleb. Used both to separate
# voices and to compare them with references. Measured 2026-12-07 on held-out
# speeches of the 7 candidates: chunk EER 0.2%, against 23.5% for the
# wespeaker_en_voxceleb_resnet34 it replaced.
EMBEDDING = Model(
    f"{_RELEASES}/speaker-recongition-models/3dspeaker_speech_eres2net_sv_en_voxceleb_16k.onnx",
    "c4947caf150b8502fdd75bbe4089b971ab1ec42e90ee3ba547faca2cde44d9ee")


def fetch_model(model: Model, cache: Path) -> Path:
    """Downloaded once, checked against its pin, unpacked if an archive.

    Unpacked beside the cache and renamed into place, so a crash halfway
    leaves no half-written model for the next run to load.
    """
    target = cache / model.name
    if target.exists():
        return target
    cache.mkdir(parents=True, exist_ok=True)
    r = httpx.get(model.url, follow_redirects=True, timeout=600)
    r.raise_for_status()
    digest = hashlib.sha256(r.content).hexdigest()
    if digest != model.sha256:
        raise RuntimeError(f"{model.name}: sha256 {digest}, pinned {model.sha256}")
    with tempfile.TemporaryDirectory(dir=cache) as tmp:
        if model.url.endswith(".tar.bz2"):
            with tarfile.open(fileobj=io.BytesIO(r.content), mode="r:bz2") as tar:
                tar.extractall(tmp, filter="data")
            (Path(tmp) / model.name).rename(target)
        else:
            (Path(tmp) / model.name).write_bytes(r.content)
            (Path(tmp) / model.name).rename(target)
    return target


def audio(url: str) -> np.ndarray:
    """The video's sound as 16 kHz mono samples."""
    with tempfile.TemporaryDirectory() as tmp:
        _ytdlp(["-f", "bestaudio", "-o", f"{tmp}/audio.%(ext)s", url])
        src = next(Path(tmp).iterdir())
        # S603/S607: ffmpeg from PATH, reading a file this function just wrote.
        pcm = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error",  # noqa: S603, S607
                              "-i", str(src), "-ac", "1", "-ar", str(SAMPLE_RATE),
                              "-f", "f32le", "-"], capture_output=True, check=True).stdout
    return np.frombuffer(pcm, dtype=np.float32)


@dataclass(frozen=True)
class Turn:
    start: float
    end: float
    speaker: int
    text: str


Segment = tuple[float, float, int]


def separate(samples: np.ndarray, cache: Path) -> list[Segment]:
    """Who spoke when, as anonymous speakers."""
    threads = os.cpu_count() or 1
    diarizer = sherpa_onnx.OfflineSpeakerDiarization(sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                model=str(fetch_model(SEGMENTATION, cache) / "model.onnx")),
            num_threads=threads),
        embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=str(fetch_model(EMBEDDING, cache)), num_threads=threads),
        # -1: the number of speakers is not known in advance.
        clustering=sherpa_onnx.FastClusteringConfig(num_clusters=-1,
                                                    threshold=CLUSTER_THRESHOLD)))
    return [(s.start, s.end, s.speaker) for s in diarizer.process(samples).sort_by_start_time()]


def chunks(segments: list[Segment]) -> list[Segment]:
    """Segments cut into pieces short enough to embed one voice at a time."""
    out = []
    for start, end, spk in segments:
        t = start
        while end - t >= voiceprint.MIN_CHUNK_S:
            e = min(t + voiceprint.CHUNK_S, end)
            out.append((t, e, spk))
            t = e
    return out


def embed(samples: np.ndarray, segments: list[Segment], cache: Path) -> list[Voice]:
    """Each anonymous speaker's talk time and chunk embeddings."""
    ex = sherpa_onnx.SpeakerEmbeddingExtractor(sherpa_onnx.SpeakerEmbeddingExtractorConfig(
        model=str(fetch_model(EMBEDDING, cache)), num_threads=os.cpu_count() or 1))
    pieces = chunks(segments)
    by: dict[int, list[np.ndarray]] = {}
    for start, end, spk in pieces:
        st = ex.create_stream()
        st.accept_waveform(SAMPLE_RATE, samples[int(start * SAMPLE_RATE):int(end * SAMPLE_RATE)])
        st.input_finished()
        by.setdefault(spk, []).append(np.asarray(ex.compute(st), dtype=np.float32))
    talk: Counter[int] = Counter()
    for start, end, spk in segments:
        talk[spk] += end - start
    return [Voice(speaker=spk, seconds=talk[spk], chunks=voiceprint.unit(np.stack(e)))
            for spk, e in by.items()]


def transcribe(samples: np.ndarray, segments: list[Segment], cache: Path,
               asr: str = "tiny") -> list[Turn]:
    """What each segment said, one Whisper window at a time."""
    threads = os.cpu_count() or 1
    w = fetch_model(ASR[asr], cache)
    recognizer = sherpa_onnx.OfflineRecognizer.from_whisper(
        encoder=str(w / f"{asr}-encoder.int8.onnx"), decoder=str(w / f"{asr}-decoder.int8.onnx"),
        tokens=str(w / f"{asr}-tokens.txt"), language="fr", num_threads=threads)
    pieces = []
    for seg_start, seg_end, spk in segments:
        start = seg_start
        while start < seg_end:
            end = min(start + WHISPER_WINDOW_S, seg_end)
            pieces.append((start, end, spk))
            start = end
    streams = []
    for start, end, _ in pieces:
        stream = recognizer.create_stream()
        stream.accept_waveform(SAMPLE_RATE,
                               samples[int(start * SAMPLE_RATE):int(end * SAMPLE_RATE)])
        streams.append(stream)
    recognizer.decode_streams(streams)
    return [Turn(start, end, speaker, s.result.text.strip())
            for (start, end, speaker), s in zip(pieces, streams, strict=True)
            if s.result.text.strip()]


def listen(samples: np.ndarray, cache: Path, asr: str = "tiny") -> tuple[list[Turn], list[Voice]]:
    """Separate, embed and transcribe a recording."""
    segments = separate(samples, cache)
    return transcribe(samples, segments, cache, asr), embed(samples, segments, cache)


References = dict[str, np.ndarray]


def window_audio(url: str, start: int, end: int) -> np.ndarray:
    """One window of a video's sound. The whole track is downloaded and cut
    here: yt-dlp's ``--download-sections`` streams the range through ffmpeg
    and took over 180 s for a 15-minute window (2026-12-08), where the whole
    track of the same video downloads in seconds."""
    return audio(url)[start * SAMPLE_RATE:end * SAMPLE_RATE]


def references(people: list[dict], cache: Path, voices: Path, audio=window_audio,
               ) -> tuple[References, voiceprint.ReferenceReport | None]:
    """The reference vectors, rebuilt only when ``voice:`` entries or the model change.
    The report is ``None`` when they came from the local cache."""
    ws = voiceprint.windows(people)
    fp = voiceprint.fingerprint(ws, EMBEDDING.name)
    path = voices / f"references.{fp}.npz"
    refs = voiceprint.load(path, fp)
    if refs is not None:
        return refs, None

    def listen_voices(samples):
        return embed(samples, separate(samples, cache), cache)

    refs, report = voiceprint.build(people, listen_voices, audio)
    if not report.problems:
        voiceprint.save(path, refs, fp)
    return refs, report


def to_document(lead: Lead, said: list[Turn], speakers: Collection[int]) -> Document:
    own = [t for t in said if t.speaker in speakers]
    text = " ".join(t.text for t in own)
    return Document(
        # Documents are keyed by URL and content fingerprint. Two candidates in
        # one video share the URL; without this the second would overwrite the
        # first. Their turns differ, so fingerprinting the text keeps both.
        fingerprint=hashlib.sha256(text.encode()).hexdigest()[:16],
        person=lead.person, source_id=lead.source_id, kind="video",
        # Whose words, not who hosts: the candidate's own speech is tier 1
        # wherever it is broadcast. Unconfirmed, because a comparison named the
        # speaker, not a record — the editor confirms by ear at the timestamp.
        tier=Tier.OWN_WORDS, tier_confirmed=False,
        url=lead.url, title=lead.title, date=lead.date,
        text=text,
        cues=[Cue(t=int(t.start), line=t.text) for t in own],
    )


@dataclass
class Report:
    examined: int = 0
    promoted: int = 0
    skipped: Counter[str] = field(default_factory=Counter)
    errors: dict[str, str] = field(default_factory=dict)

    def summary(self) -> str:
        lines = [f"video leads examined {self.examined} · promoted to documents {self.promoted}"]
        lines += [f"  {n:>4} {why}" for why, n in self.skipped.most_common()]
        lines += [f"  ERR {url}: {err}" for url, err in self.errors.items()]
        return "\n".join(lines)


def run(store: Store, people: list[dict], cache: Path, asr: str = "tiny",
        voices: Path | None = None) -> Report:
    """Promote the video leads whose candidate's voice is heard. Each lead is
    examined once per ASR model, so a better model re-examines everything.

    Nothing is examined if the references fail their checks: a lead left
    unexamined is retried tomorrow, a lead judged against a bad reference is
    marked done and never looked at again."""
    report = Report()
    refs, ref_report = references(people, cache, voices or cache / "voices")
    if ref_report is not None and ref_report.problems:
        report.errors["references"] = "; ".join(ref_report.problems)
        return report
    # A video naming two candidates is two leads, but it is heard once.
    heard: dict[str, tuple[list[Turn], list[Voice]]] = {}
    for lead in store.leads():
        done = f"{lead.url_hash}:{lead.person}:transcribed:{asr}"
        if ":video:" not in lead.source_id or not store.is_new(done):
            continue
        report.examined += 1
        try:
            why = _examine(lead, refs, store, cache, asr, heard)
        except Exception as e:  # one video must not stop the others
            report.errors[lead.url] = f"{type(e).__name__}: {e}"[:300]
            continue  # not marked done: tomorrow tries again
        if why:
            report.skipped[why] += 1
        else:
            report.promoted += 1
        store.mark_seen(done, lead.url)
        store.commit()
    return report


def _examine(lead: Lead, refs: dict[str, np.ndarray], store: Store, cache: Path, asr: str,
             heard: dict) -> str | None:
    """``None`` if the lead became a document, otherwise why not."""
    if lead.person not in refs:
        return "no voice reference for this candidate"
    # Free before paid: captions cost one request, audio costs minutes of compute.
    cues = captions(lead.url)
    if cues is not None and not mentions_ai(flatten(cues)):
        return "captions do not mention AI"
    if lead.url not in heard:
        heard[lead.url] = listen(audio(lead.url), cache, asr)
    said, voices = heard[lead.url]
    speakers = voiceprint.voices_of(lead.person, voices, refs)
    if not speakers:
        return "the candidate's voice is not heard"
    doc = to_document(lead, said, speakers)
    if not mentions_ai(doc.text):
        return "the candidate's voice does not mention AI"
    store.add_document(doc)
    return None


if __name__ == "__main__":
    import argparse

    import yaml

    ap = argparse.ArgumentParser(
        description="Turn video leads into documents: audio → speaker turns → "
                    "the voices that match the candidate's reference recordings.")
    ap.add_argument("--db", default="data/observatoire.db")
    ap.add_argument("--sources", default="sources.yaml")
    ap.add_argument("--asr", default="tiny", choices=sorted(ASR),
                    help="Whisper size; larger is slower and hears better")
    cache_root = Path.home() / ".cache" / "observatoire"
    ap.add_argument("--models", type=Path, default=cache_root / "models",
                    help="where downloaded models are kept between runs")
    ap.add_argument("--voices", type=Path, default=cache_root / "voices",
                    help="where reference vectors are kept. Biometric data: never commit it")
    ap.add_argument("--references-only", action="store_true",
                    help="build and check the reference vectors, print the report, stop")
    args = ap.parse_args()

    people = yaml.safe_load(Path(args.sources).read_text(encoding="utf-8"))["people"]
    if args.references_only:
        _, rep = references(people, args.models, args.voices)
        print(rep.summary() if rep else "references unchanged (cached)")
        raise SystemExit(1 if rep and rep.problems else 0)
    store = Store(args.db)
    report = run(store, people, args.models, args.asr, args.voices)
    store.close()
    print(report.summary())
    raise SystemExit(1 if report.errors else 0)
