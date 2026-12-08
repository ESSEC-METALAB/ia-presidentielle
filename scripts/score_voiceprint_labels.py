"""Score speaker attribution against the ear labels in gold/voiceprint_labels.csv.

The sheet is blind: each row is a link and "Is this voice X?". What picked each
clip, and its score, are in gold/voiceprint_labels.key.csv — do not open it
while labelling. Clips were chosen so both errors can be measured: voices the
voiceprint attributes (precision), the best voice it rejected (misses), and
the old rule's dominant voice (baseline). Built by
experiments/speaker_id/build_label_sheet.py on 2026-12-07.

    uv run python scripts/score_voiceprint_labels.py

'mixed' and 'unsure' are reported, not scored. The last lines print the score
of every yes and no clip: re-pick voiceprint.MATCH_SCORE from them.
"""
import csv
from pathlib import Path

from observatoire.voiceprint import MATCH_AGREE, MATCH_SCORE

ROOT = Path(__file__).resolve().parents[1]
LABEL = "LABEL (yes / no / mixed / unsure)"

labels = {r["clip"]: r[LABEL].strip().lower()
          for r in csv.DictReader((ROOT / "gold/voiceprint_labels.csv").open(encoding="utf-8"))}
key = list(csv.DictReader((ROOT / "gold/voiceprint_labels.key.csv").open(encoding="utf-8")))

todo = [c for c in key if labels.get(c["clip"], "") not in ("yes", "no", "mixed", "unsure")]
if todo:
    print(f"{len(todo)} of {len(key)} clips not labelled yet (first: clip {todo[0]['clip']})")
scored = [c for c in key if labels.get(c["clip"]) in ("yes", "no")]
print(f"{len(scored)} clips scored, {len(key) - len(todo) - len(scored)} mixed/unsure\n")


def report(name, says_candidate):
    tp = sum(says_candidate(c) and labels[c["clip"]] == "yes" for c in scored)
    fp = sum(says_candidate(c) and labels[c["clip"]] == "no" for c in scored)
    fn = sum((not says_candidate(c)) and labels[c["clip"]] == "yes" for c in scored)
    prec = f"{tp / (tp + fp):.0%}" if tp + fp else "n/a"
    rec = f"{tp / (tp + fn):.0%}" if tp + fn else "n/a"
    print(f"{name:46} precision {prec:>4}  recall {rec:>4}   TP {tp} FP {fp} FN {fn}")
    for c in scored:
        if says_candidate(c) and labels[c["clip"]] == "no":
            print(f"    wrong: clip {c['clip']}, gold row {c['n']}, {c['candidate']}, score {c['score']}")


# The old rule names the dominant voice when it attributes, nothing otherwise.
report("old rule (dominant voice of a titled video)",
       lambda c: "current_rule_dominant_voice" in c["method"] and c["rule_attributes"] == "True")
report(f"voiceprint (score ≥ {MATCH_SCORE}, agreement ≥ {MATCH_AGREE})",
       lambda c: float(c["score"]) >= MATCH_SCORE and float(c["agree"]) >= MATCH_AGREE)
print("\nscores, to re-pick the threshold:")
for lab in ("yes", "no"):
    s = sorted(float(c["score"]) for c in scored if labels[c["clip"]] == lab)
    print(f"  {lab:3}: " + " ".join(f"{x:.2f}" for x in s))
