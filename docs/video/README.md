# YouTube analysis: a developer's guide

How a video becomes a timestamped quote, which file does what, and what to
leave alone. For *why* the rules exist, read the root `CLAUDE.md` first.

## The pipeline

```
sources.yaml (type: video)
   │
   ▼
fetch.fetch_video ── yt-dlp --flat-playlist lists the channel
   │
   ├─ speakers: single → captions → transcript.parse_vtt → AI prefilter → Document
   │     (one speaker by construction: a speech added by hand)
   │
   └─ speakers: multi  → Lead (an interview: captions can't say who speaks)
                           │
                           ▼
                transcribe.run  (self-hosted Mac only)
                  1. captions mention AI?            no → stays a lead
                  2. audio (yt-dlp + ffmpeg, 16 kHz mono)
                  3. separate  → anonymous voices 0, 1, 2…   (pyannote segmentation + ERes2Net)
                  4. embed     → a vector per 8 s chunk of each voice
                  5. transcribe→ Whisper, per turn
                  6. voiceprint.voices_of → which voices are the candidate?
                                                     none → stays a lead
                  7. Document(tier 1, tier_confirmed=False) with the candidate's turns only
                           │
                           ▼
extract.to_claims ── the LLM proposes quotes; transcript.locate finds each one
                     in the cues. The result is the timestamp; None = quote not
                     in the transcript, so the claim is fabricated and dropped.
```

## Files

| File | What it does |
|---|---|
| `observatoire/fetch.py` | `fetch_video`, `captions`, `_ytdlp` (raises on any yt-dlp failure, on purpose) |
| `observatoire/transcript.py` | Cleans YouTube VTT, runs the two-tier AI prefilter, and maps a quote to its second (`locate`) |
| `observatoire/transcribe.py` | The stage that turns leads into documents: audio, voice separation, embeddings, Whisper, the pinned models |
| `observatoire/voiceprint.py` | Says who a voice is: thresholds, reference windows, reference self-checks, cache |
| `sources.yaml` → `voice:` | Each candidate's reference recordings (URL + `from`/`to`), chosen by an editor |
| `scripts/score_voiceprint_labels.py` | Scores the attribution against the ear-labelled clips |
| `experiments/speaker_id/` | The measurements behind every number below; not part of the package |

## How a voice gets a name

1. **References.** For each candidate, `transcribe.references` cuts the `voice:`
   windows out of the videos, separates the voices, and keeps the
   longest-talking voice of each window. Their average is the candidate's
   reference vector.
2. **Self-checks.** A person's windows must agree with each other
   (≥ `REFERENCE_CONSISTENCY`), and no two people may sound alike (< `MATCH_SCORE`).
   If either check fails, **the stage examines nothing**: a lead judged against a
   bad reference is marked done and never retried.
3. **Matching.** A voice in an interview is the candidate only if all of these hold:
   - its cosine with the reference is ≥ `MATCH_SCORE` (0.70);
   - ≥ `MATCH_AGREE` (80%) of its chunks are nearer this candidate than anyone else (this catches a host merged into the guest);
   - it talks for ≥ `MIN_VOICE_S` (15 s).

   Otherwise nobody is named, and that is the expected answer for most videos.

The model only turns audio into vectors. The name comes from the references an
editor chose, and the decision is a fixed comparison. That is what keeps the
project's rule that *the model never reports provenance*.

## Run it locally

```bash
brew install ffmpeg
uv tool install 'yt-dlp[default]@latest'      # must be current: old releases get HTTP 403
uv sync --all-extras

# Build and check the references (first run ~30 min; cached afterwards)
uv run python -m observatoire.transcribe --references-only

# Promote the video leads in a database
uv run python -m observatoire.transcribe --db data/observatoire.db

uv run pytest tests/test_transcribe.py tests/test_voiceprint.py tests/test_transcript.py
```

The models are downloaded once into `~/.cache/observatoire/models` and checked
against their sha256. The references live in `~/.cache/observatoire/voices`.

## Where it runs

- **Not GitHub-hosted CI.** YouTube answers "Sign in to confirm you're not a bot"
  to caption and audio downloads from GitHub's servers. Listing still works.
- **The self-hosted Mac** (label `observatoire-video`), through
  `.github/workflows/video-smoke.yml`. It runs on a throwaway database, and its
  output is a workflow artifact.
- **Not `daily.yml`** until the ear labels are in (see below).

## Do not

- **Commit, upload or log the reference vectors.** They are biometric data
  (RGPD art. 9) and the repo is public. They are rebuilt from `sources.yaml` and
  the pinned model, and stored with 0600 permissions.
- **Use a title as evidence of who speaks.** The rule this replaced did that and
  was right on 5 of 14 interviews.
- **Set `tier_confirmed=True` on a video document.** An editor confirms by ear,
  at the timestamp.
- **Make `_ytdlp` quiet on failure.** A blocked download and a video without AI
  content would then look identical.
- **Add retries or a lower threshold when nothing matches.** Abstaining is correct.

## Open work

- **Thresholds are provisional.** Label `gold/voiceprint_labels.csv` by ear (58
  blind clips; don't open the `.key.csv` while labelling), then run
  `scripts/score_voiceprint_labels.py` and re-pick `MATCH_SCORE` / `MATCH_AGREE`.
- **Cost.** About 17 min of CPU per hour of video on an M5 Max, because ERes2Net
  runs twice per chunk (once inside the diarizer, once in `embed`). Reusing the
  diarizer's embeddings is the first optimisation to try.
- **Philippe's two reference windows** agree at only 0.71, so add a third.
- **Transcripts.** Whisper `tiny` mishears often; the quote gate catches it, but
  recall suffers. Add a larger model as a new row in `transcribe.ASR`.
- **Before production.** The DPO must sign off on voiceprints, and the ERes2Net
  weights' licence must be checked.
