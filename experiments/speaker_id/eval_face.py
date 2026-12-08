"""Option 3 — faces. Enroll each candidate's face from 3 minutes of each
enrollment speech, then, per diarized voice in an interview: while this voice
talks, how often is the candidate's face on screen, and how often is it the
largest face (a stand-in for active-speaker detection)?

Runs in its own venv (insightface + onnxruntime + opencv), not the project's:
    <venv>/bin/python -I eval_face.py
insightface's buffalo_l weights are licensed for non-commercial research only."""
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import cv2  # noqa: E402
import numpy as np  # noqa: E402
from corpus import CACHE, ENROLL, YT, interviews  # noqa: E402
from insightface.app import FaceAnalysis  # noqa: E402

VIDEO, FFRAMES, ENRV = CACHE / "video", CACHE / "fframes", CACHE / "enroll_video"
STEP = 2
MATCH = 0.40  # ArcFace cosine; the usual operating point for buffalo_l


def enroll_clip(vid):
    """3 minutes of 720p video from the same 35%-in window the audio used."""
    out = ENRV / f"{vid}.mp4"
    if out.exists():
        return out
    ENRV.mkdir(parents=True, exist_ok=True)
    dur = len(np.load(CACHE / "audio" / f"{vid}.npy", mmap_mode="r")) / 16000
    a = int(0.35 * dur) if dur > 1200 else int(dur * 0.2)
    subprocess.run(["yt-dlp", "--no-update", "-q", "-f", "bv*[height<=720]", "--download-sections",
                    f"*{a}-{a + 180}", "--force-keyframes-at-cuts", "--remux-video", "mp4",
                    "-o", str(out), YT + vid], check=True)
    return out


def frames(src, tag, step):
    out = FFRAMES / tag
    if not (out.exists() and any(out.iterdir())):
        out.mkdir(parents=True, exist_ok=True)
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(src), "-vf",
                        f"fps=1/{step}", "-q:v", "3", f"{out}/%06d.jpg"], check=True)
    return sorted(out.glob("*.jpg"))


def faces(app, imgs):
    """[(frame_index, [(area, emb)])], cached per frame directory."""
    import pickle
    cache = imgs[0].parent.with_suffix(".faces.pkl")
    if cache.exists():
        return pickle.loads(cache.read_bytes())
    res = _faces(app, imgs)
    cache.write_bytes(pickle.dumps(res))
    return res


def _faces(app, imgs):
    res = []
    for p in imgs:
        fs = app.get(cv2.imread(str(p)))
        res.append(((int(p.stem) - 1),
                    [(float((f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1])), f.normed_embedding)
                     for f in fs]))
    return res


def enroll(app):
    cent = {}
    for person, vids in ENROLL.items():
        embs = []
        for v in vids:
            for _, fs in faces(app, frames(enroll_clip(v), f"enr_{v}", 5)):
                if fs:
                    embs.append(max(fs, key=lambda f: f[0])[1])  # largest face
        E = np.stack(embs)
        # The speaker dominates a speech video; keep faces close to the medoid.
        med = E[(E @ E.T).sum(1).argmax()]
        keep = E[E @ med > 0.5]
        c = keep.mean(0)
        cent[person] = c / np.linalg.norm(c)
        print(f"enrolled {person}: {len(keep)}/{len(E)} faces", flush=True)
    return cent


if __name__ == "__main__":
    app = FaceAnalysis(name="buffalo_l", providers=["CPUExecutionProvider"])
    app.prepare(ctx_id=-1, det_size=(640, 640))
    cent = enroll(app)
    people = list(cent)
    C = np.stack([cent[p] for p in people])
    sims = C @ C.T
    print("max cross-candidate face similarity:", float((sims - np.eye(len(C)) * 2).max()))
    out = []
    for r in interviews():
        vid, slug = r["id"], r["candidate"]
        i = people.index(slug)
        fr = faces(app, frames(next(VIDEO.glob(f"{vid}.*")), vid, STEP))
        segs = json.loads((CACHE / "emb" / f"{vid}.segments.json").read_text())
        seen = largest = 0
        talk, vis, big = {}, {}, {}
        for idx, fs in fr:
            t = idx * STEP
            on = [(a, float(e @ C[i])) for a, e in fs]
            is_on = any(s >= MATCH for _, s in on)
            is_big = bool(on) and max(on)[1] >= MATCH  # largest face is the candidate
            seen += is_on
            largest += is_big
            spk = next((k for s, e, k in segs if s <= t < e), None)
            if spk is None:
                continue
            talk[spk] = talk.get(spk, 0) + 1
            vis[spk] = vis.get(spk, 0) + is_on
            big[spk] = big.get(spk, 0) + is_big
        voices = {k: (talk[k] * STEP, vis[k] / talk[k], big[k] / talk[k])
                  for k in talk if talk[k] * STEP >= 15}
        best = max(voices, key=lambda k: voices[k][2]) if voices else None
        nxt = sorted([v[2] for k, v in voices.items() if k != best], reverse=True)
        row = dict(n=int(r["n"]), id=vid, candidate=slug, expect=r["expect"],
                   face_frames=seen / max(len(fr), 1), largest_frames=largest / max(len(fr), 1),
                   best_voice=best, best_voice_big=voices[best][2] if best is not None else 0.0,
                   next_voice_big=nxt[0] if nxt else 0.0)
        out.append(row)
        print(f"{row['n']:>2} {slug:19} expect={r['expect']:7} face={row['face_frames']:5.1%} "
              f"largest={row['largest_frames']:5.1%} bestVoice={best} "
              f"big={row['best_voice_big']:.0%} next={row['next_voice_big']:.0%}", flush=True)
    (CACHE / "face_results.json").write_text(json.dumps(out))
