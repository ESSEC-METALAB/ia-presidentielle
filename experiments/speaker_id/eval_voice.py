"""Option 1 — voice enrollment. Score each embedder on held-out speeches (known
truth), then apply the best one to the 26 gold interviews."""
import json
import sys

import numpy as np
from corpus import CACHE, ENROLL, HELDOUT, interviews
from embed import EMBEDDERS

EMB = CACHE / "emb"
MIN_VOICE_S = 15.0  # a cluster with less talk time than this is not scored


def load(vid, model):
    z = np.load(EMB / f"{vid}.{model}.npz")
    e = z["emb"] / np.linalg.norm(z["emb"], axis=1, keepdims=True)
    return z["start"], z["end"], z["speaker"], e


def unit(v):
    return v / np.linalg.norm(v)


def clusters(vid, model):
    """{speaker: (talk_seconds, centroid, chunk_embs)}"""
    s, e, k, x = load(vid, model)
    out = {}
    for spk in np.unique(k):
        m = k == spk
        out[int(spk)] = (float((e[m] - s[m]).sum()), unit(x[m].mean(0)), x[m])
    return out


def dominant(vid, model):
    c = clusters(vid, model)
    return c[max(c, key=lambda k: c[k][0])]


def enroll(model):
    return {p: unit(np.concatenate([dominant(v, model)[2] for v in vids]).mean(0))
            for p, vids in ENROLL.items()}


def eer(gen, imp):
    ts = np.sort(np.concatenate([gen, imp]))
    frr = np.array([(gen < t).mean() for t in ts])
    far = np.array([(imp >= t).mean() for t in ts])
    i = int(np.abs(frr - far).argmin())
    return (frr[i] + far[i]) / 2, ts[i]


def heldout(model):
    cent = enroll(model)
    people = list(cent)
    C = np.stack([cent[p] for p in people])
    gen, imp, top1, n = [], [], 0, 0
    cgen, cimp, ctop = [], [], 0
    for p, vid in HELDOUT.items():
        _, c, chunks = dominant(vid, model)
        S = chunks @ C.T
        i = people.index(p)
        gen += list(S[:, i])
        imp += list(np.delete(S, i, axis=1).ravel())
        top1 += int((S.argmax(1) == i).sum())
        n += len(S)
        cs = C @ c
        cgen.append(cs[i])
        cimp += list(np.delete(cs, i))
        ctop += int(cs.argmax() == i)
    e, t = eer(np.array(gen), np.array(imp))
    return dict(model=model, chunk_eer=e, chunk_thr=t, chunk_top1=top1 / n,
                cluster_top1=ctop / len(HELDOUT), gen_min=min(cgen), imp_max=max(cimp),
                margin=min(cgen) - max(cimp))


def apply(model, thr):
    cent = enroll(model)
    people = list(cent)
    C = np.stack([cent[p] for p in people])
    rows = []
    for r in interviews():
        cl = clusters(r["id"], model)
        total = sum(v[0] for v in cl.values())
        found = {}
        for spk, (secs, c, _) in cl.items():
            if secs < MIN_VOICE_S:
                continue
            sc = C @ c
            j = int(sc.argmax())
            if sc[j] >= thr:
                found.setdefault(people[j], [0.0, 0.0])
                found[people[j]][0] += secs
                found[people[j]][1] = max(found[people[j]][1], float(sc[j]))
        named = found.get(r["candidate"])
        rows.append(dict(
            n=int(r["n"]), channel=r["channel"], candidate=r["candidate"], expect=r["expect"],
            old_rule=r["rule"], old_share=r["top_voice_share"],
            voice="present" if named else "absent",
            share=f"{named[0] / total:.0%}" if named else "",
            score=f"{named[1]:.2f}" if named else "",
            others={p: f"{v[0] / total:.0%}" for p, v in found.items() if p != r["candidate"]},
            n_voices=len(cl), title=r["title"][:70]))
    return rows


if __name__ == "__main__":
    res = [heldout(m) for m in EMBEDDERS]
    print(f"{'model':58} {'chunkEER':>8} {'chunk@1':>7} {'clus@1':>6} {'genMin':>6} {'impMax':>6} {'margin':>6}")
    for r in res:
        print(f"{r['model']:58} {r['chunk_eer']:8.1%} {r['chunk_top1']:7.1%} {r['cluster_top1']:6.0%} "
              f"{r['gen_min']:6.2f} {r['imp_max']:6.2f} {r['margin']:6.2f}")
    best = max(res, key=lambda r: (r["margin"], -r["chunk_eer"]))
    thr = (best["gen_min"] + best["imp_max"]) / 2
    print(f"\nbest: {best['model']}  cluster threshold = {thr:.2f}\n")
    rows = apply(best["model"], thr)
    for r in rows:
        ok = "" if r["expect"] == "?" else ("✓" if r["expect"] == r["voice"] else "✗")
        old = "" if r["expect"] == "?" else (
            "✓" if (r["old_rule"] == "attributes") == (r["expect"] == "present") else "✗")
        print(f"{r['n']:>2} {r['candidate']:19} expect={r['expect']:7} old={r['old_rule']:10}{old:1} "
              f"voice={r['voice']:7}{ok:1} {r['share']:>4} {r['score']:>5} others={r['others']} | {r['title']}")
    (CACHE / "voice_results.json").write_text(json.dumps(dict(models=res, best=best["model"],
                                                              thr=thr, rows=rows), default=float))
    sys.exit(0)
