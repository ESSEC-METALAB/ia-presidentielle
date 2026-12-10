"""Diarizer backed by Mistral's Voxtral transcription API: the recording's French words,
split into anonymous voices (speaker_1, speaker_2...).

Voxtral can also name voices from reference clips; it is not used: measured on
2026-12-09, it gave a journalist's questions to a candidate of the same sex, and named
nobody when given one clip only. Naming is the voice namer's job, from what is said.
"""

import threading
import time

import httpx

from observatoire.domain.errors import SourceUnavailableError
from observatoire.domain.models import VoiceTurn

API_URL = "https://api.mistral.ai/v1/audio/transcriptions"
MODEL = "voxtral-mini-transcribe-3"


class VoxtralDiarizer:
    def __init__(
        self,
        http: httpx.Client,
        *,
        api_key: str,
        model: str = MODEL,
        attempts: int = 6,
        retry_seconds: float = 10,
        at_once: int = 8,
    ) -> None:
        self._http = http
        self._api_key = api_key
        self._model = model
        self._attempts = attempts
        self._retry_seconds = retry_seconds
        # Voxtral answers 502, 504 or 520 to about one request in three (measured on
        # 2026-12-10, whatever the load): a few at once, each tried again shortly.
        self._slots = threading.BoundedSemaphore(at_once)

    def diarize(self, audio: bytes, filename: str) -> list[VoiceTurn]:
        """Retried on a passing error (HTTP 504 on 2026-12-09): the audio is already paid for."""
        for attempt in range(1, self._attempts + 1):
            try:
                with self._slots:
                    return self._once(audio, filename)
            except SourceUnavailableError:
                if attempt == self._attempts:
                    raise
                time.sleep(self._retry_seconds * attempt)
        raise SourceUnavailableError(filename, "voxtral: no attempt")

    def _once(self, audio: bytes, filename: str) -> list[VoiceTurn]:
        try:
            response = self._http.post(
                API_URL,
                headers={"Authorization": f"Bearer {self._api_key}"},
                files={"file": (filename, audio, "audio/mpeg")},
                data={
                    "model": self._model,
                    "diarize": "true",
                    "language": "fr",
                    "timestamp_granularities": "segment",
                },
            )
        except httpx.HTTPError as error:
            raise SourceUnavailableError(filename, f"voxtral: {type(error).__name__}") from error
        if response.is_error:
            raise SourceUnavailableError(filename, f"voxtral: HTTP {response.status_code}")
        return merged(response.json().get("segments") or [])


def merged(segments: list[dict[str, object]]) -> list[VoiceTurn]:
    """Consecutive segments of one voice joined into one turn."""
    turns: list[VoiceTurn] = []
    for s in segments:
        text = " ".join(str(s.get("text") or "").split())
        if not text:
            continue
        speaker = str(s.get("speaker_id") or "unknown")
        start, end = float(s.get("start") or 0), float(s.get("end") or 0)  # type: ignore[arg-type]
        if turns and turns[-1].speaker == speaker:
            last = turns[-1]
            turns[-1] = VoiceTurn(
                speaker=speaker, start=last.start, end=end, text=f"{last.text} {text}"
            )
        else:
            turns.append(VoiceTurn(speaker=speaker, start=start, end=end, text=text))
    return turns
