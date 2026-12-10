"""Diarize every corpus video (production config) and embed each turn with
several speaker-embedding models. Writes CACHE/emb/<vid>.<model>.npz. Resumable."""
import json
import sys
from concurrent.futures import ProcessPoolExecutor

import numpy as np
import sherpa_onnx
from corpus import AUDIO, CACHE, ENROLL, HELDOUT, MODELS

SR = 16_000
EMBEDDERS = [
    "wespeaker_en_voxceleb_resnet34",  # production (also the diarization clusterer)
    "wespeaker_en_voxceleb_resnet293_LM",
    "wespeaker_en_voxceleb_CAM++_LM",
    "3dspeaker_speech_eres2net_sv_en_voxceleb_16k",
    "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced",
    "nemo_en_titanet_large",
]
SPEECHES = {v for vs in ENROLL.values() for v in vs} | set(HELDOUT.values())
CHUNK_S, MIN_S = 8.0, 1.5
THREADS = 3
OUT = CACHE / "emb"


def window(vid: str, n: int) -> tuple[int, int]:
    """Speeches: a 15-minute window from 35% in (skips warm-up acts). Interviews: all."""
    if vid in SPEECHES and n > 20 * 60 * SR:
        a = int(0.35 * n)
        return a, min(n, a + 15 * 60 * SR)
    return 0, n


def diarize(samples: np.ndarray) -> list[tuple[float, float, int]]:
    d = sherpa_onnx.OfflineSpeakerDiarization(sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                model=str(MODELS / "sherpa-onnx-pyannote-segmentation-3-0/model.onnx")),
            num_threads=THREADS),
        embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=str(MODELS / "wespeaker_en_voxceleb_resnet34.onnx"), num_threads=THREADS),
        clustering=sherpa_onnx.FastClusteringConfig(num_clusters=-1)))
    return [(s.start, s.end, s.speaker) for s in d.process(samples).sort_by_start_time()]


def chunks(segs):
    for start, end, spk in segs:
        t = start
        while end - t >= MIN_S:
            e = min(t + CHUNK_S, end)
            yield t, e, spk
            t = e


def work(vid: str) -> str:
    samples = np.load(AUDIO / f"{vid}.npy")
    a, b = window(vid, len(samples))
    seg_file = OUT / f"{vid}.segments.json"
    if seg_file.exists():
        segs = json.loads(seg_file.read_text())
    else:
        segs = [(s + a / SR, e + a / SR, k) for s, e, k in diarize(samples[a:b])]
        seg_file.write_text(json.dumps(segs))
    pieces = list(chunks(segs))
    for m in EMBEDDERS:
        out = OUT / f"{vid}.{m}.npz"
        if out.exists():
            continue
        ex = sherpa_onnx.SpeakerEmbeddingExtractor(sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=str(MODELS / f"{m}.onnx"), num_threads=THREADS))
        embs = []
        for s, e, _ in pieces:
            st = ex.create_stream()
            st.accept_waveform(SR, samples[int(s * SR):int(e * SR)])
            st.input_finished()
            embs.append(np.array(ex.compute(st), dtype=np.float32))
        np.savez(out, start=np.array([p[0] for p in pieces]), end=np.array([p[1] for p in pieces]),
                 speaker=np.array([p[2] for p in pieces]), emb=np.stack(embs))
    return f"{vid}: {len(segs)} turns, {len({k for *_, k in segs})} voices, {len(pieces)} chunks"


if __name__ == "__main__":
    from corpus import all_ids
    OUT.mkdir(parents=True, exist_ok=True)
    with ProcessPoolExecutor(6) as ex:
        for msg in ex.map(work, all_ids()):
            print(msg, flush=True)
    sys.exit(0)
