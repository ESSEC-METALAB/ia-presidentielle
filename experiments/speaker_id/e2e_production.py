"""The production code path (transcribe.separate → embed → voiceprint.voices_of),
with the references built from sources.yaml, over the 26 gold interviews.
Reuses audio downloaded by download.py. ASR is skipped: attribution only."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import numpy as np  # noqa: E402
import yaml  # noqa: E402
from corpus import AUDIO, ROOT, interviews  # noqa: E402

from observatoire import transcribe, voiceprint  # noqa: E402

MODELS = Path.home() / ".cache/observatoire/models"
VOICES = Path.home() / ".cache/observatoire/voices"

people = yaml.safe_load((ROOT / "sources.yaml").read_text(encoding="utf-8"))["people"]
refs, rep = transcribe.references(people, MODELS, VOICES)
assert rep is None, "references should already be built and cached"

right = wrong = 0
for r in interviews():
    samples = np.load(AUDIO / f"{r['id']}.npy")
    voices = transcribe.embed(samples, transcribe.separate(samples, MODELS), MODELS)
    verdicts = voiceprint.judge(voices, refs, r["candidate"])
    hit = [v for v in verdicts if v.is_match and v.nearest == r["candidate"]]
    secs = sum(v.seconds for v in hit)
    said = "present" if hit else "absent"
    mark = ""
    if r["expect"] != "?":
        ok = said == r["expect"]
        right += ok
        wrong += not ok
        mark = "✓" if ok else "✗"
    best = max(verdicts, key=lambda v: v.score)
    print(f"{r['n']:>2} {r['candidate']:19} expect={r['expect']:7} says={said:7}{mark:1} "
          f"{secs:5.0f}s  best voice {best.score:.2f}/{best.agree:.0%} "
          f"({len(voices)} voices) | {r['title'][:55]}", flush=True)
print(f"\nrows with a title expectation: {right} right, {wrong} wrong")
