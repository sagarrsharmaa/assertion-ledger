"""Google Gemini provider. Needs the extra: pip install "assertion-ledger[gemini]"."""

import json
import os
import time
from typing import Any

from pydantic import BaseModel

from assertion_ledger.errors import LedgerError

DEFAULT_MODEL = "gemini-3.1-flash-lite"


class GeminiLLM:
    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        *,
        api_key: str | None = None,
        temperature: float = 0.0,
        max_attempts: int = 5,
    ):
        try:
            from google import genai
        except ImportError as exc:  # pragma: no cover - depends on the environment
            raise LedgerError(
                'Gemini support needs: pip install "assertion-ledger[gemini]"'
            ) from exc
        key = api_key or os.environ.get("GEMINI_API_KEY")
        if not key:
            raise LedgerError("set GEMINI_API_KEY (or pass api_key=...)")
        self.model_id = model
        self.temperature = temperature
        self.max_attempts = max_attempts
        self._client = genai.Client(api_key=key)

    def generate(self, *, system: str, user: str, schema: type[BaseModel]) -> dict[str, Any]:
        from google.genai import types

        config = types.GenerateContentConfig(
            system_instruction=system,
            temperature=self.temperature,
            response_mime_type="application/json",
            response_schema=schema,
        )
        resp = with_retries(
            lambda: self._client.models.generate_content(
                model=self.model_id, contents=user, config=config
            ),
            self.max_attempts,
        )
        return json.loads(resp.text)


def with_retries(call: Any, max_attempts: int = 5) -> Any:
    """Retry rate limits (429) and overloads (500/503) with exponential backoff."""
    from google.genai import errors

    for attempt in range(max_attempts):
        try:
            return call()
        except errors.APIError as exc:
            if exc.code not in (429, 500, 503) or attempt == max_attempts - 1:
                raise
            time.sleep(min(60, 4 * 2**attempt))
    raise RuntimeError("unreachable")  # pragma: no cover
