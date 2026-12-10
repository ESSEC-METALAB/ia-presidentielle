"""Score every option on the rows whose title states who speaks (TITLE_EXPECT).
Question asked of each: "is the title's candidate heard at length in this video?"
Run in the face venv (needs the cached outputs of the other scripts)."""
import json
import re
import sys
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from corpus import CACHE, interviews  # noqa: E402

THR, AGREE, MIN_S = 0.70, 0.8, 15


def voice_present(tag, n):
    rows = {r["n"]: r for r in json.loads((CACHE / f"crosscheck{tag}.json").read_text())}
    v = [x for x in rows[n]["voices"] if x["voice"] >= THR and x["agree"] >= AGREE and x["secs"] >= MIN_S]
    return bool(v), sum(x["secs"] for x in v)


def voice_and_face(tag, n):
    rows = {r["n"]: r for r in json.loads((CACHE / f"crosscheck{tag}.json").read_text())}
    v = [x for x in rows[n]["voices"]
         if x["voice"] >= THR and x["agree"] >= AGREE and x["secs"] >= MIN_S and x["face"] >= 0.3]
    return bool(v)


ocr = {r["n"]: r for r in json.loads((CACHE / "ocr_results.json").read_text())}
face = {r["n"]: r for r in json.loads((CACHE / "face_results.json").read_text())}


def norm(s):
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()


GUEST_AFTER = r"(etait l.invite|invite|a repondu|repond|face aux questions|tient un meeting|salue|declare|appelle)"
GUEST_BEFORE = r"(avec|recevons|recoit|interview de|questions de)"


def description_says_guest(vid, name):
    d = norm(json.loads((CACHE / "meta" / f"{vid}.json").read_text()).get("description") or "")
    n = norm(name)
    return bool(re.search(re.escape(n) + r".{0,80}?" + GUEST_AFTER, d)
                or re.search(GUEST_BEFORE + r".{0,40}?" + re.escape(n), d))


import yaml  # noqa: E402
from corpus import ROOT  # noqa: E402

names = {p["slug"]: p["name"] for p in yaml.safe_load((ROOT / "sources.yaml").read_text())["people"]}

methods = {
    "current rule (title + dominant voice)": lambda r: r["rule"] == "attributes",
    "1 voiceprint (prod diarization)": lambda r: voice_present("", int(r["n"]))[0],
    "1 voiceprint (ERes2Net diarization t0.7)": lambda r: voice_present("t0.7", int(r["n"]))[0],
    "2 banner OCR (per voice)": lambda r: ocr[int(r["n"])]["best_voice_hit"] >= 0.2
    and ocr[int(r["n"])]["best_voice_hit"] - ocr[int(r["n"])]["next_voice_hit"] >= 0.1,
    "3 face is largest while voice talks": lambda r: face[int(r["n"])]["best_voice_big"] >= 0.5,
    "4 description names candidate as guest": lambda r: description_says_guest(r["id"], names[r["candidate"]]),
    "1+3 voiceprint AND face agree": lambda r: voice_and_face("t0.7", int(r["n"])),
}

if __name__ == "__main__":
    rows = interviews()
    lab = [r for r in rows if r["expect"] != "?"]
    print(f"{'method':44} {'acc':>5} {'FP':>3} {'FN':>3}   per row (labelled: " +
          " ".join(r["n"] for r in lab) + ")")
    for name, f in methods.items():
        pred = {r["n"]: f(r) for r in rows}
        fp = sum(pred[r["n"]] and r["expect"] == "absent" for r in lab)
        fn = sum((not pred[r["n"]]) and r["expect"] == "present" for r in lab)
        marks = " ".join(("✓" if pred[r["n"]] == (r["expect"] == "present") else "✗").rjust(len(r["n"]))
                         for r in lab)
        print(f"{name:44} {(len(lab) - fp - fn) / len(lab):5.0%} {fp:3} {fn:3}   {marks}")
    print("\nunlabelled rows (title can't tell) — what each says:")
    unl = [r for r in rows if r["expect"] == "?"]
    print(f"{'':44} " + " ".join(r["n"].rjust(2) for r in unl))
    for name, f in methods.items():
        print(f"{name:44} " + " ".join(("Y" if f(r) else ".").rjust(2) for r in unl))
