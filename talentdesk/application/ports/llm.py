from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from talentdesk.application.ports.port import Port
from talentdesk.config import DEFAULT_CHAT_MODEL, DEFAULT_PRO_MODEL


@runtime_checkable
class LLMProvider(Protocol):
    def chat_model(self, model: str, *, streaming: bool | None = None, **kwargs: Any) -> Any: ...

    def default_chat_model_name(self, default: str = "gemini-2.5-flash") -> str: ...

    def default_pro_model_name(self, default: str = "gemini-2.5-pro") -> str: ...


def response_text(response: Any) -> str:
    content = getattr(response, "content", response)
    if isinstance(content, list):
        return "".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content).strip()
    return (content or "").strip()


llm = Port("language model")


def language_model() -> LLMProvider:
    return llm


def model_name(pro: bool = False) -> str:
    if pro:
        return llm.default_pro_model_name(DEFAULT_PRO_MODEL)
    return llm.default_chat_model_name(DEFAULT_CHAT_MODEL)
