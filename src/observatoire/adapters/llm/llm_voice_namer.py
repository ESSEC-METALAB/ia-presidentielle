"""Voice namer backed by any LLMClient: who each voice of a diarized programme is, from
the versioned prompt `name_voices.v2.md`, the video's heading and what each voice says;
then, before publication, a second reading of the words given to a candidate
(`confirm_voice.v1.md`)."""

import hashlib
import json
from collections.abc import Mapping, Sequence

from pydantic import ValidationError

from observatoire.adapters.llm.prompt_template import _LEADING_COMMENT, PROMPTS_DIR
from observatoire.domain.annotation import Prompt, ResponseSchema
from observatoire.domain.errors import MalformedAnnotationError
from observatoire.domain.models import VoiceCheck, VoiceName, VoiceNames, VoiceTurn
from observatoire.domain.ports import LLMClient

PROMPT = "name_voices.v2"
CONFIRM_PROMPT = "confirm_voice.v1"
# The words sent for a second reading: their start, where a voice says who it is.
CONFIRM_CHARS = 15_000
# A transcript longer than this keeps its start, where guests are introduced, and its end.
MAX_CHARS = 60_000
ROLES = ("journalist", "other", "unknown")


class LLMVoiceNamer:
    def __init__(self, client: LLMClient, name: str = PROMPT) -> None:
        self._client = client
        self._system, self._version = _prompt(client, name)
        self._confirm_system, self._confirm_version = _prompt(client, CONFIRM_PROMPT)

    def confirm(self, heading: str, candidate: str, words: str) -> VoiceCheck:
        user = f"Candidate: {candidate}\n\n{heading}\n\n---\n\nThe voice's words:\n\n"
        user += words[:CONFIRM_CHARS]
        prompt = Prompt(version=self._confirm_version, system=self._confirm_system, user=user)
        schema = json.dumps(VoiceCheck.model_json_schema())
        response = self._client.complete(prompt, ResponseSchema(name="check", json_schema=schema))
        try:
            return VoiceCheck.model_validate_json(response.content)
        except ValidationError as error:
            raise MalformedAnnotationError("voice check unreadable") from error

    def name(
        self, heading: str, turns: Sequence[VoiceTurn], candidates: Mapping[str, str]
    ) -> list[VoiceName]:
        schema = VoiceNames.model_json_schema()
        schema["$defs"]["VoiceName"]["properties"]["who"]["enum"] = [*candidates, *ROLES]
        talk: dict[str, float] = {}
        for t in turns:
            talk[t.speaker] = talk.get(t.speaker, 0) + t.end - t.start
        user = (
            "Candidates:\n"
            + "\n".join(f"- `{cid}`: {label}" for cid, label in candidates.items())
            + f"\n\n{heading}\n\nVoices and talk time: "
            + ", ".join(
                f"{k} {v / 60:.1f} min" for k, v in sorted(talk.items(), key=lambda kv: -kv[1])
            )
            + "\n\n---\n\n"
            + transcript(turns)
        )
        prompt = Prompt(version=self._version, system=self._system, user=user)
        response = self._client.complete(
            prompt, ResponseSchema(name="voices", json_schema=json.dumps(schema))
        )
        try:
            return list(VoiceNames.model_validate_json(response.content).voices)
        except ValidationError as error:
            raise MalformedAnnotationError("voice names unreadable") from error


def _prompt(client: LLMClient, name: str) -> tuple[str, str]:
    raw = (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")
    system = _LEADING_COMMENT.sub("", raw).strip()
    digest = hashlib.sha256(system.encode()).hexdigest()[:12]
    return system, f"{client.model}+{name}@{digest}"


def transcript(turns: Sequence[VoiceTurn]) -> str:
    lines = []
    for t in turns:
        minutes, seconds = divmod(int(t.start), 60)
        lines.append(f"[{minutes}:{seconds:02d}] {t.speaker}: {t.text}")
    text = "\n".join(lines)
    if len(text) <= MAX_CHARS:
        return text
    return f"{text[: MAX_CHARS * 2 // 3]}\n[…]\n{text[-MAX_CHARS // 3 :]}"
