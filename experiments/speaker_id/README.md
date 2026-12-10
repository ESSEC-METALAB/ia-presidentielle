# Speaker identification experiment (2026-12-07)

Experiment, not part of the package and not linted by CI. Audio, video and caches live in `~/.cache/observatoire/speaker_id/` (~8 GB).

Question: in a broadcaster video whose title names a candidate, is that candidate heard, and which voice is theirs?

## Corpus
- Enrollment: 2–3 single-speaker speeches per candidate (`corpus.ENROLL`).
- Held-out: 1 speech per candidate from a different event (`corpus.HELDOUT`), ground truth known.
- Interviews: the 26 rows of `gold/speakers.csv`. 14 of them have an expectation read from the title (`corpus.TITLE_EXPECT`). These are not ear labels.

## Pipeline order
`download.py` → `embed.py` → `eval_voice.py` → `rediarize.py` → `download_video.py` → `eval_ocr.py` → `eval_face.py` (face venv) → `crosscheck.py [t0.7]` → `score_all.py` → `build_label_sheet.py`. Ear labels are scored by `scripts/score_voiceprint_labels.py`.

## Results
Held-out speeches (7 candidates, ~10 s chunks):

| embedder | chunk EER | voice-level top-1 | genuine min / impostor max |
|---|---|---|---|
| wespeaker resnet34 (production) | 23.5% | 71% | 0.85 / 0.95 (overlap) |
| wespeaker resnet293_LM | 24.6% | 86% | overlap |
| wespeaker CAM++_LM | 32.7% | 57% | overlap |
| **3D-Speaker ERes2Net (voxceleb)** | **0.2%** | **100%** | **0.81 / 0.49** |
| 3D-Speaker CAM++ zh_en advanced | 1.9% | 100% | 0.80 / 0.67 |
| NeMo TitaNet-large | 1.5% | 100% | 0.77 / 0.53 |

Interviews, on the 14 rows with a title expectation ("is the named candidate heard at length?"):

| method | accuracy | FP | FN |
|---|---|---|---|
| current rule (title + dominant voice > 50%) | 36% | 7 | 2 |
| 1 voiceprint, production diarization | 93% | 0 | 1 |
| 1 voiceprint, ERes2Net diarization t0.7 | 93% | 1* | 0 |
| 2 banner OCR, per voice | 57% | 0 | 6 |
| 3 face is the largest face while the voice talks | 93% | 0 | 1 |
| 4 description regex (guest phrasing) | 93% | 1 | 0 |
| 1+3 voiceprint AND face | 100% | 0 | 0 |

\* Row 13 has a 30 s cluster scoring 0.83 for Mélenchon. It is probably a sound bite, so the "FP" may be a mislabel. Verify by ear.

Voice-match operating point: cluster score ≥ 0.70, ≥ 80% of chunks agreeing, ≥ 15 s of talk time.

## Production code path (2026-12-08)
`e2e_production.py` runs `transcribe.separate → embed → voiceprint.voices_of`, with references built from `sources.yaml` by `python -m observatoire.transcribe --references-only`:

- **References:** all 7 passed their checks. Own-window consistency was 0.71–0.97 (Philippe lowest, at 0.71: add a third window). The closest pair of different candidates scored 0.43.
- **Interviews:** 13/14 rows with a title expectation were right. The miss is row 13, a probable 30 s Mélenchon sound bite, to be settled by ear.
- **Cost on an M5 Max (CPU):** references took 31 min for 3.5 h of speech. The 26 interviews (9.3 h) took 2 h 42 min, about 17 min of compute per hour of video. ERes2Net is run twice per chunk, once inside the diarizer and once to embed; that is the first thing to optimise.
