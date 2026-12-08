"""Option 5 (no new dependency): same pyannote segmentation, but cluster with
the ERes2Net embedder instead of production's resnet34, at a few thresholds.
Writes CACHE/emb2/<vid>.t<thr>.segments.json and the ERes2Net chunk embeddings."""
import json
import sys
from concurrent.futures import ProcessPoolExecutor

import numpy as np
import sherpa_onnx
from corpus import AUDIO, CACHE, MODELS, interviews
from embed import THREADS, chunks

SR = 16_000
M = "3dspeaker_speech_eres2net_sv_en_voxceleb_16k"
OUT = CACHE / "emb2"
THRESHOLDS = [0.5, 0.6, 0.7]


def diarize(samples, thr):
    d = sherpa_onnx.OfflineSpeakerDiarization(sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                model=str(MODELS / "sherpa-onnx-pyannote-segmentation-3-0/model.onnx")),
            num_threads=THREADS),
        embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=str(MODELS / f"{M}.onnx"), num_threads=THREADS),
        clustering=sherpa_onnx.FastClusteringConfig(num_clusters=-1, threshold=thr)))
    return [(s.start, s.end, s.speaker) for s in d.process(samples).sort_by_start_time()]


def work(vid):
    samples = np.load(AUDIO / f"{vid}.npy")
    ex = sherpa_onnx.SpeakerEmbeddingExtractor(sherpa_onnx.SpeakerEmbeddingExtractorConfig(
        model=str(MODELS / f"{M}.onnx"), num_threads=THREADS))
    msg = [vid]
    for thr in THRESHOLDS:
        f = OUT / f"{vid}.t{thr}.npz"
        if f.exists():
            continue
        segs = diarize(samples, thr)
        pieces = list(chunks(segs))
        embs = []
        for s, e, _ in pieces:
            st = ex.create_stream()
            st.accept_waveform(SR, samples[int(s * SR):int(e * SR)])
            st.input_finished()
            embs.append(np.array(ex.compute(st), dtype=np.float32))
        (OUT / f"{vid}.t{thr}.segments.json").write_text(json.dumps(segs))
        np.savez(f, start=np.array([p[0] for p in pieces]), end=np.array([p[1] for p in pieces]),
                 speaker=np.array([p[2] for p in pieces]), emb=np.stack(embs))
        msg.append(f"t{thr}:{len({k for *_, k in segs})}v")
    return " ".join(msg)


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    with ProcessPoolExecutor(6) as ex:
        for m in ex.map(work, [r["id"] for r in interviews()]):
            print(m, flush=True)
    sys.exit(0)
