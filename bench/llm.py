"""A small Gemini client for the baselines: disk cache, rate limit, retries, token counts.

- Every response is cached in bench/.cache/ keyed by a hash of the exact request, so
  re-running the benchmark is free and reproducible.
- Live calls are spaced `min_interval` seconds apart to stay inside free-tier limits.
- 429/500/503 errors are retried with exponential backoff.
"""

import hashlib
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel

CACHE_DIR = Path(__file__).parent / ".cache"
CHAT_MODEL = "gemini-3.1-flash-lite"  # same model as the mini-RAG the baseline ports
EMBED_MODEL = "gemini-embedding-001"
TEMPERATURE = 0.2  # same as the mini-RAG


class AnswerSchema(BaseModel):
    """What every LLM baseline must return. Abstaining is always allowed."""

    abstain: bool
    answer: float | None
    reason: str


@dataclass
class LLMResult:
    parsed: dict
    tokens_in: int
    tokens_out: int
    latency_ms: float
    cached: bool


def _key(payload: dict) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


class Gemini:
    def __init__(self, *, min_interval: float = 4.5, max_attempts: int = 6, offline: bool = False):
        load_dotenv(Path(__file__).parent.parent / ".env")
        self.min_interval = min_interval
        self.max_attempts = max_attempts
        self.offline = offline  # True: only use the cache, never call the API
        self._client = None
        self._last_call = 0.0
        (CACHE_DIR / "chat").mkdir(parents=True, exist_ok=True)
        (CACHE_DIR / "embed").mkdir(parents=True, exist_ok=True)
        self.live_calls = 0

    @property
    def client(self):  # noqa: ANN201
        if self._client is None:
            from google import genai

            self._client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
        return self._client

    def _wait_turn(self) -> None:
        delay = self.min_interval - (time.monotonic() - self._last_call)
        if delay > 0:
            time.sleep(delay)
        self._last_call = time.monotonic()

    def _with_retries(self, fn):  # noqa: ANN001, ANN202
        from google.genai import errors

        for attempt in range(self.max_attempts):
            self._wait_turn()
            try:
                return fn()
            except errors.APIError as exc:
                if exc.code not in (429, 500, 503) or attempt == self.max_attempts - 1:
                    raise
                time.sleep(min(120, 5 * 2**attempt))
        raise RuntimeError("unreachable")

    def answer_json(
        self,
        system: str,
        user: str,
        *,
        schema: type[BaseModel] = AnswerSchema,
        temperature: float = TEMPERATURE,
    ) -> LLMResult:
        """One structured call. The cache key covers model, temperature, prompts and schema."""
        payload = {
            "model": CHAT_MODEL,
            "t": temperature,
            "system": system,
            "user": user,
            "schema": schema.model_json_schema(),
        }
        path = CACHE_DIR / "chat" / f"{_key(payload)}.json"
        if path.exists():
            hit = json.loads(path.read_text())
            return LLMResult(
                hit["parsed"], hit["tokens_in"], hit["tokens_out"], hit["latency_ms"], True
            )
        if self.offline:
            raise RuntimeError("offline mode: response not cached")
        from google.genai import types

        config = types.GenerateContentConfig(
            system_instruction=system,
            temperature=temperature,
            response_mime_type="application/json",
            response_schema=schema,
        )
        start = time.monotonic()
        resp = self._with_retries(
            lambda: self.client.models.generate_content(
                model=CHAT_MODEL, contents=user, config=config
            )
        )
        latency = (time.monotonic() - start) * 1000
        self.live_calls += 1
        parsed = json.loads(resp.text)
        usage = resp.usage_metadata
        record = {
            "parsed": parsed,
            "tokens_in": usage.prompt_token_count or 0,
            "tokens_out": usage.candidates_token_count or 0,
            "latency_ms": latency,
        }
        path.write_text(json.dumps(record, ensure_ascii=False))
        return LLMResult(parsed, record["tokens_in"], record["tokens_out"], latency, False)

    def embed(self, texts: list[str], task_type: str) -> list[list[float]]:
        """Embed texts, using the cache per text. Missing ones are fetched in batches of 50."""
        keys = [_key({"model": EMBED_MODEL, "task": task_type, "text": t}) for t in texts]
        out: dict[str, list[float]] = {}
        missing = []
        for key, text in zip(keys, texts, strict=True):
            path = CACHE_DIR / "embed" / f"{key}.json"
            if path.exists():
                out[key] = json.loads(path.read_text())
            else:
                missing.append((key, text))
        if missing and self.offline:
            raise RuntimeError("offline mode: embeddings not cached")
        from google.genai import types

        for start in range(0, len(missing), 50):
            batch = missing[start : start + 50]
            resp = self._with_retries(
                lambda b=batch: self.client.models.embed_content(
                    model=EMBED_MODEL,
                    contents=[t for _, t in b],
                    config=types.EmbedContentConfig(task_type=task_type),
                )
            )
            self.live_calls += 1
            for (key, _), emb in zip(batch, resp.embeddings, strict=True):
                out[key] = list(emb.values)
                (CACHE_DIR / "embed" / f"{key}.json").write_text(json.dumps(out[key]))
        return [out[k] for k in keys]
