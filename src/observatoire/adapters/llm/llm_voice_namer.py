"""Voice namer backed by any LLMClient: who each voice of a diarized programme is, from
the versioned prompt `name_voices.v1.md`, the video's heading and what each voice says."""

import hashlib
import json
from collections.abc import Mapping, Sequence

from pydantic import ValidationError

from observatoire.adapters.llm.prompt_template import _LEADING_COMMENT, PROMPTS_DIR
from observatoire.domain.annotation import Prompt, ResponseSchema
from observatoire.domain.errors import MalformedAnnotationError
from observatoire.domain.models import VoiceName, VoiceNames, VoiceTurn
from observatoire.domain.ports import LLMClient

PROMPT = "name_voices.v1"
# A transcript longer than this keeps its start, where guests are introduced, and its end.
MAX_CHARS = 60_000
ROLES = ("journalist", "other", "unknown")


class LLMVoiceNamer:
    def __init__(self, client: LLMClient, name: str = PROMPT) -> None:
        raw = (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")
        self._client = client
        self._system = _LEADING_COMMENT.sub("", raw).strip()
        digest = hashlib.sha256(self._system.encode()).hexdigest()[:12]
        self._version = f"{client.model}+{name}@{digest}"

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


def transcript(turns: Sequence[VoiceTurn]) -> str:
    lines = []
    for t in turns:
        minutes, seconds = divmod(int(t.start), 60)
        lines.append(f"[{minutes}:{seconds:02d}] {t.speaker}: {t.text}")
    text = "\n".join(lines)
    if len(text) <= MAX_CHARS:
        return text
    return f"{text[: MAX_CHARS * 2 // 3]}\n[…]\n{text[-MAX_CHARS // 3 :]}"
