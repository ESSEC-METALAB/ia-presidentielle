"""Per voice: does the voiceprint (option 1) agree with the face on screen (option 3)?
Run in the face venv. Pass a diarization tag ('' = production, 't0.6' = ERes2Net clustering)."""
import json
import pickle
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import eval_face as F  # noqa: E402
import numpy as np  # noqa: E402
from corpus import CACHE, interviews  # noqa: E402

M = "3dspeaker_speech_eres2net_sv_en_voxceleb_16k"
TAG = sys.argv[1] if len(sys.argv) > 1 else ""


def unit(v):
    return v / np.linalg.norm(v)


def load(vid):
    if TAG:
        z = np.load(CACHE / "emb2" / f"{vid}.{TAG}.npz")
        segs = json.loads((CACHE / "emb2" / f"{vid}.{TAG}.segments.json").read_text())
    else:
        z = np.load(CACHE / "emb" / f"{vid}.{M}.npz")
        segs = json.loads((CACHE / "emb" / f"{vid}.segments.json").read_text())
    e = z["emb"] / np.linalg.norm(z["emb"], axis=1, keepdims=True)
    return z["start"], z["end"], z["speaker"], e, segs


def voice_centroids():
    from corpus import ENROLL
    out = {}
    for p, vids in ENROLL.items():
        X = []
        for v in vids:
            z = np.load(CACHE / "emb" / f"{v}.{M}.npz")
            e = z["emb"] / np.linalg.norm(z["emb"], axis=1, keepdims=True)
            k, d = z["speaker"], z["end"] - z["start"]
            top = max(np.unique(k), key=lambda s: d[k == s].sum())
            X.append(e[k == top])
        out[p] = unit(np.concatenate(X).mean(0))
    return out


def face_centroids():
    out = {}
    for p, vids in F.ENROLL.items():
        E = []
        for v in vids:
            for _, fs in pickle.loads((F.FFRAMES / f"enr_{v}.faces.pkl").read_bytes()):
                if fs:
                    E.append(max(fs, key=lambda f: f[0])[1])
        E = np.stack(E)
        med = E[(E @ E.T).sum(1).argmax()]
        out[p] = unit(E[E @ med > 0.5].mean(0))
    return out


if __name__ == "__main__":
    vc, fc = voice_centroids(), face_centroids()
    P = list(vc)
    C = np.stack([vc[p] for p in P])
    rows = []
    for r in interviews():
        i = P.index(r["candidate"])
        s, e, k, x, segs = load(r["id"])
        fr = pickle.loads((F.FFRAMES / f"{r['id']}.faces.pkl").read_bytes())
        voices = []
        for spk in np.unique(k):
            m = k == spk
            secs = float((e[m] - s[m]).sum())
            if secs < 15:
                continue
            vs = float(C[i] @ unit(x[m].mean(0)))
            agree = float(((x[m] @ C.T).argmax(1) == i).mean())
            n = b = 0
            for idx, fs in fr:
                t = idx * F.STEP
                if next((kk for a, z, kk in segs if a <= t < z), None) != spk:
                    continue
                n += 1
                b += bool(fs) and float(max(fs, key=lambda f: f[0])[1] @ fc[r["candidate"]]) >= F.MATCH
            voices.append(dict(spk=int(spk), secs=secs, voice=vs, agree=agree, face=b / max(n, 1)))
        rows.append(dict(n=int(r["n"]), expect=r["expect"], candidate=r["candidate"], voices=voices))
        shown = [v for v in voices if v["voice"] >= 0.5 or v["face"] >= 0.3]
        print(f"{r['n']:>2} {r['expect']:7} {r['candidate']:19} " + " | ".join(
            f"v{v['spk']}:{v['secs']:.0f}s voice={v['voice']:.2f}/{v['agree']:.0%} face={v['face']:.0%}"
            for v in sorted(shown, key=lambda v: -v["secs"])))
    (CACHE / f"crosscheck{TAG}.json").write_text(json.dumps(rows))
