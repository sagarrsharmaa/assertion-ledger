"""A thin provider interface: one structured-output call. Swappable and benchmarked."""

from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel


@runtime_checkable
class StructuredLLM(Protocol):
    model_id: str  # recorded in asserted_by, e.g. "gemini-3.1-flash-lite"

    def generate(self, *, system: str, user: str, schema: type[BaseModel]) -> dict[str, Any]:
        """Return JSON matching `schema` (the caller validates it)."""
        ...


class ScriptedLLM:
    """For tests and demos: returns canned responses and records every prompt.

    `responses` is a list consumed in order, or a function (system, user) -> response.
    """

    def __init__(
        self,
        responses: list[dict[str, Any]] | Callable[[str, str], dict[str, Any]],
        *,
        model_id: str = "scripted",
    ):
        self.model_id = model_id
        self._responses = responses
        self.calls: list[tuple[str, str]] = []

    def generate(self, *, system: str, user: str, schema: type[BaseModel]) -> dict[str, Any]:
        self.calls.append((system, user))
        if callable(self._responses):
            return self._responses(system, user)
        if not self._responses:
            raise RuntimeError("ScriptedLLM has no responses left")
        return self._responses.pop(0)
