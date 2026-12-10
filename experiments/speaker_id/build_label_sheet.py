"""Build a blind ear-labelling sheet for the voiceprint experiment.

For each gold interview, clips are picked so that BOTH errors can be measured,
not just the system's hits:
  - every voice the voiceprint attributes to the candidate      (precision)
  - the best-scoring voice it does NOT attribute, if any ≥ 0.40  (misses)
  - the current rule's dominant voice                           (baseline)
One clip per voice: its longest turn, played for at most 15 s.

The labeller sees only a link and a name. Which method picked a clip, and its
score, live in a separate key so the labels are not anchored on them.
Clips are shuffled with a fixed seed.

    gold/voiceprint_labels.csv           -> the sheet to fill in (LABEL column)
    gold/voiceprint_labels.key.csv -> what each clip was (do not open while labelling)
"""
import csv
import json
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import numpy as np  # noqa: E402
import yaml  # noqa: E402
from corpus import CACHE, ROOT, interviews  # noqa: E402
from crosscheck import M, unit, voice_centroids  # noqa: E402

THR, AGREE, MIN_S = 0.70, 0.8, 15
TAG = "t0.7"
names = {p["slug"]: p["name"] for p in yaml.safe_load((ROOT / "sources.yaml").read_text())["people"]}


def voices(vid, tag, C, i):
    if tag:
        z = np.load(CACHE / "emb2" / f"{vid}.{tag}.npz")
        segs = json.loads((CACHE / "emb2" / f"{vid}.{tag}.segments.json").read_text())
    else:
        z = np.load(CACHE / "emb" / f"{vid}.{M}.npz")
        segs = json.loads((CACHE / "emb" / f"{vid}.segments.json").read_text())
    x = z["emb"] / np.linalg.norm(z["emb"], axis=1, keepdims=True)
    out = {}
    for spk in np.unique(z["speaker"]):
        m = z["speaker"] == spk
        secs = float((z["end"][m] - z["start"][m]).sum())
        turns = [(s, e) for s, e, k in segs if k == spk]
        out[int(spk)] = dict(secs=secs, score=float(C[i] @ unit(x[m].mean(0))),
                             agree=float(((x[m] @ C.T).argmax(1) == i).mean()),
                             turn=max(turns, key=lambda t: t[1] - t[0]))
    return out


def main():
    vc = voice_centroids()
    P = list(vc)
    C = np.stack([vc[p] for p in P])
    clips = []
    for r in interviews():
        vid, slug = r["id"], r["candidate"]
        i = P.index(slug)
        new = voices(vid, TAG, C, i)
        picked = []
        hits = [k for k, v in new.items()
                if v["score"] >= THR and v["agree"] >= AGREE and v["secs"] >= MIN_S]
        picked += [("voiceprint_attributes", new[k]) for k in hits]
        rest = [k for k, v in new.items() if k not in hits and v["secs"] >= MIN_S]
        if rest:
            k = max(rest, key=lambda k: new[k]["score"])
            if new[k]["score"] >= 0.40:
                picked.append(("voiceprint_best_rejected", new[k]))
        old = voices(vid, "", C, i)
        dom = max(old.values(), key=lambda v: v["secs"])
        picked.append(("current_rule_dominant_voice", dom))
        for method, v in picked:
            s, e = v["turn"]
            clips.append(dict(n=r["n"], vid=vid, candidate=slug, method=method,
                              rule_attributes=r["rule"] == "attributes",
                              score=round(v["score"], 3), agree=round(v["agree"], 2),
                              voice_secs=round(v["secs"]), start=int(s),
                              length=int(min(e - s, 15))))
    # one row per distinct moment: overlapping picks collapse, keeping all methods
    merged = {}
    for c in clips:
        key = (c["vid"], c["start"] // 5)
        if key in merged:
            merged[key]["method"] += "+" + c["method"]
        else:
            merged[key] = c
    rows = list(merged.values())
    random.Random(20261207).shuffle(rows)
    for j, c in enumerate(rows, 1):
        c["clip"] = j

    with (ROOT / "gold/voiceprint_labels.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["clip", "listen_at", "seconds", "question",
                    "LABEL (yes / no / mixed / unsure)", "who_if_not", "notes"])
        for c in rows:
            s = c["start"]
            w.writerow([c["clip"], f"https://www.youtube.com/watch?v={c['vid']}&t={s}s",
                        c["length"], f"Is this voice {names[c['candidate']]}?", "", "", ""])
    with (ROOT / "gold/voiceprint_labels.key.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["clip", "n", "vid", "candidate", "method", "rule_attributes",
                                           "score", "agree", "voice_secs", "start", "length"])
        w.writeheader()
        w.writerows(sorted(rows, key=lambda c: c["clip"]))
    print(f"{len(rows)} clips from {len({c['vid'] for c in rows})} videos, "
          f"~{sum(c['length'] for c in rows) / 60:.0f} min of audio")
    from collections import Counter
    print(Counter(m for c in rows for m in c["method"].split("+")))


if __name__ == "__main__":
    main()
