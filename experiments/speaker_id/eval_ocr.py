"""Option 2 — on-screen name banners. OCR the lower part of a frame every 2 s,
then ask, per diarized voice: while this voice talks, how often is the
candidate's full name on screen?"""
import json
import re
import subprocess
import sys
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import yaml
from corpus import CACHE, ROOT, interviews

VIDEO, FRAMES, OCR = CACHE / "video", CACHE / "frames", CACHE / "ocr"
STEP = 2  # seconds between frames
people = yaml.safe_load((ROOT / "sources.yaml").read_text(encoding="utf-8"))["people"]


def norm(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().upper()
    return re.sub(r"[^A-Z]+", " ", s)


FULL = {p["slug"]: re.compile(r"\b" + r"\s*".join(norm(p["name"]).split()) + r"\b") for p in people}
LAST = {p["slug"]: re.compile(r"\b" + norm(p["name"]).split()[-1] + r"\b") for p in people}


def frames(vid):
    out = FRAMES / vid
    if out.exists() and any(out.iterdir()):
        return out
    out.mkdir(parents=True, exist_ok=True)
    src = next(VIDEO.glob(f"{vid}.*"))
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(src), "-vf",
                    f"fps=1/{STEP},crop=iw:ih*0.45:0:ih*0.55,scale=iw*2:-1,format=gray",
                    "-q:v", "3", f"{out}/%06d.jpg"], check=True)
    return out


def ocr_one(p: Path):
    r = subprocess.run(["tesseract", str(p), "-", "-l", "fra", "--psm", "11"],
                       capture_output=True, text=True)
    return r.stdout


def ocr(vid):
    f = OCR / f"{vid}.json"
    if f.exists():
        return json.loads(f.read_text())
    imgs = sorted(frames(vid).glob("*.jpg"))
    with ThreadPoolExecutor(14) as ex:
        texts = list(ex.map(ocr_one, imgs))
    # ffmpeg numbers from 1; frame i is at ~ (i - 1) * STEP seconds
    res = [((int(p.stem) - 1) * STEP, norm(t)) for p, t in zip(imgs, texts, strict=True)]
    f.write_text(json.dumps(res))
    return res


def per_voice(vid, slug):
    segs = json.loads((CACHE / "emb" / f"{vid}.segments.json").read_text())
    res = ocr(vid)
    talk, hits = {}, {}
    for t, text in res:
        spk = next((k for s, e, k in segs if s <= t < e), None)
        if spk is None:
            continue
        talk[spk] = talk.get(spk, 0) + 1
        hits[spk] = hits.get(spk, 0) + bool(FULL[slug].search(text))
    return {k: (talk[k] * STEP, hits[k] / talk[k]) for k in talk}, res


if __name__ == "__main__":
    OCR.mkdir(parents=True, exist_ok=True)
    out = []
    for r in interviews():
        vid, slug = r["id"], r["candidate"]
        voices, res = per_voice(vid, slug)
        full = np.mean([bool(FULL[slug].search(t)) for _, t in res])
        last = np.mean([bool(LAST[slug].search(t)) for _, t in res])
        cand = {k: v for k, v in voices.items() if v[0] >= 15}
        best = max(cand, key=lambda k: cand[k][1]) if cand else None
        others = sorted([v[1] for k, v in cand.items() if k != best], reverse=True)
        sample = next((t.strip()[:90] for _, t in res if FULL[slug].search(t)), "")
        row = dict(n=int(r["n"]), id=vid, candidate=slug, expect=r["expect"],
                   full_name_frames=float(full), last_name_frames=float(last),
                   best_voice=best, best_voice_hit=cand[best][1] if best is not None else 0.0,
                   next_voice_hit=others[0] if others else 0.0, sample=sample)
        out.append(row)
        print(f"{row['n']:>2} {slug:19} expect={r['expect']:7} full={full:5.1%} last={last:5.1%} "
              f"bestVoice={best} hit={row['best_voice_hit']:.0%} next={row['next_voice_hit']:.0%} | {sample}",
              flush=True)
    (CACHE / "ocr_results.json").write_text(json.dumps(out))
    sys.exit(0)
