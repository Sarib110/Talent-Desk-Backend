from __future__ import annotations

import json
import logging
import os
import re
from typing import Any

logger = logging.getLogger(__name__)

AZURE_OPENAI_MAX_RETRIES = int(os.getenv("AZURE_OPENAI_MAX_RETRIES", "10"))

AZURE_OPENAI_REASONING_EFFORT = os.getenv("AZURE_OPENAI_REASONING_EFFORT", "none").strip().lower()
_REASONING_DEPLOYMENT = re.compile(r"^(gpt-5|gpt-6|o\d)", re.IGNORECASE)

_OUTPUT_CAPS = (("gpt-4o", 16_384), ("gpt-4.1", 32_768))


def _output_cap(deployment: str) -> int | None:
    configured = os.getenv("AZURE_OPENAI_MAX_OUTPUT_TOKENS", "").strip()
    if configured.isdigit():
        return int(configured)
    return next((cap for prefix, cap in _OUTPUT_CAPS if deployment.lower().startswith(prefix)), None)


def _reasoning_params(deployment: str, params: dict[str, Any]) -> None:
    if not _REASONING_DEPLOYMENT.match(deployment):
        return
    params.setdefault("reasoning_effort", AZURE_OPENAI_REASONING_EFFORT)
    if params["reasoning_effort"] != "none":
        params.pop("temperature", None)


def _chat_endpoint() -> str:
    return (os.getenv("AZURE_OPENAI_ENDPOINT") or os.getenv("AZURE_OPENAI_CHAT_ENDPOINT") or "").strip().rstrip("/")


def _chat_api_key() -> str:
    return (os.getenv("AZURE_OPENAI_API_KEY") or os.getenv("AZURE_OPENAI_CHAT_API_KEY") or "").strip()


def _chat_api_version() -> str:
    return (
        os.getenv("AZURE_OPENAI_API_VERSION") or os.getenv("AZURE_OPENAI_CHAT_API_VERSION") or "2024-12-01-preview"
    ).strip()


def _require_chat_config() -> None:
    if not _chat_endpoint() or not _chat_api_key():
        raise RuntimeError("CLOUD_PROVIDER=azure requires AZURE_OPENAI_ENDPOINT and AZURE_OPENAI_API_KEY")


def _bare_model_name(model: str) -> str:
    name = (model or "").strip()
    lower = name.lower()
    if lower.startswith("models/"):
        return name[7:]
    if lower.startswith("publishers/google/models/"):
        return name.split("/")[-1]
    return name


def _is_vertex_style_model(model: str) -> bool:
    bare = _bare_model_name(model).lower()
    if not bare:
        return True
    if bare.startswith("gemini"):
        return True
    if "gemini" in bare:
        return True
    if bare in {"embedding-001", "text-embedding-004", "textembedding-gecko"}:
        return True
    return False


def _is_pro_tier_model(model: str) -> bool:
    bare = _bare_model_name(model).lower()
    if "flash" in bare:
        return False
    return "pro" in bare


def _configured_chat_deployment() -> str:
    deployment = (os.getenv("AZURE_OPENAI_CHAT_DEPLOYMENT") or os.getenv("AZURE_OPENAI_DEPLOYMENT") or "").strip()
    if not deployment:
        raise RuntimeError(
            "CLOUD_PROVIDER=azure requires AZURE_OPENAI_CHAT_DEPLOYMENT (Azure OpenAI deployment name, e.g. gpt-4o)"
        )
    return deployment


def _configured_pro_deployment() -> str:
    return (os.getenv("AZURE_OPENAI_PRO_DEPLOYMENT") or _configured_chat_deployment()).strip()


def resolve_azure_chat_deployment(model: str | None = None) -> str:
    raw = (model or "").strip()
    if not raw or _is_vertex_style_model(raw):
        if raw and _is_pro_tier_model(raw):
            deployment = _configured_pro_deployment()
            tier = "pro"
        else:
            deployment = _configured_chat_deployment()
            tier = "chat"
        if raw:
            logger.info(
                "Azure LLM: mapped Vertex/Gemini model %r → %s deployment %r",
                raw,
                tier,
                deployment,
            )
        return deployment
    return raw


class AzureLLMProvider:
    def default_chat_model_name(self, default: str = "gemini-2.5-flash") -> str:
        _ = default
        model = _configured_chat_deployment()
        logger.info("Using Azure OpenAI chat deployment: %s", model)
        return model

    def default_pro_model_name(self, default: str = "gemini-2.5-pro") -> str:
        _ = default
        model = _configured_pro_deployment()
        logger.info("Using Azure OpenAI PRO deployment: %s", model)
        return model

    def chat_model(self, model: str, *, streaming: bool | None = None, **kwargs: Any):
        from langchain_openai import AzureChatOpenAI

        _require_chat_config()
        deployment = resolve_azure_chat_deployment(model)
        params: dict[str, Any] = {
            "azure_endpoint": _chat_endpoint(),
            "api_key": _chat_api_key(),
            "api_version": _chat_api_version(),
            "azure_deployment": deployment,
            "model": deployment,
        }
        if streaming is not None:
            params["streaming"] = streaming
        if "temperature" in kwargs:
            params["temperature"] = kwargs.pop("temperature")
        if "max_output_tokens" in kwargs:
            params.setdefault("max_tokens", kwargs.pop("max_output_tokens"))
        cap = _output_cap(deployment)
        if cap and params.get("max_tokens") and params["max_tokens"] > cap:
            params["max_tokens"] = cap
        if kwargs.pop("response_mime_type", None) == "application/json":
            kwargs.setdefault("response_format", {"type": "json_object"})
        kwargs.pop("thinking_budget", None)
        if "response_format" in kwargs:
            rf = kwargs.pop("response_format")
            params.setdefault("model_kwargs", {})
            params["model_kwargs"].setdefault("response_format", rf)
        if "thinking_level" in kwargs:
            logger.debug(
                "Azure LLM: ignoring Vertex thinking_level=%r; reasoning effort comes from "
                "AZURE_OPENAI_REASONING_EFFORT",
                kwargs.pop("thinking_level"),
            )
        params["max_retries"] = AZURE_OPENAI_MAX_RETRIES
        params.update(kwargs)
        _reasoning_params(deployment, params)
        return AzureChatOpenAI(**params)


def _parse_json_object(text: str) -> dict[str, Any]:
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            raise
        return json.loads(match.group(0))
