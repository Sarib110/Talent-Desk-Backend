from __future__ import annotations

import json
import logging
import os
import re
from functools import lru_cache
from typing import Any

from langchain_google_genai import ChatGoogleGenerativeAI

from talentdesk.adapters.outbound.gcp_auth import get_credentials

logger = logging.getLogger(__name__)

GEMINI_TIMEOUT_SECONDS = float(os.getenv("GEMINI_TIMEOUT_SECONDS", "180") or 180)
GEMINI_MAX_RETRIES = int(os.getenv("GEMINI_MAX_RETRIES", "6") or 6)


def resolve_gcp_project() -> str:
    for key in ("GOOGLE_CLOUD_PROJECT", "GCLOUD_PROJECT", "GCP_PROJECT_ID", "PROJECT_ID"):
        v = os.getenv(key, "").strip()
        if v:
            return v
    _, project = get_credentials()
    if project:
        return project
    raise RuntimeError("GCP project is required for Vertex AI. Set GOOGLE_CLOUD_PROJECT or GCLOUD_PROJECT.")


def resolve_vertex_location() -> str:
    loc = (os.getenv("VERTEX_AI_LOCATION") or os.getenv("GOOGLE_CLOUD_LOCATION") or "").strip()
    return loc or "us-central1"


@lru_cache(maxsize=1)
def vertex_credentials():
    creds, _ = get_credentials()
    return creds


class GCPLLMProvider:
    def default_chat_model_name(self, default: str = "gemini-2.5-flash") -> str:
        model = os.getenv("GEMINI_MODEL", default).strip() or default
        logger.info("Using Gemini model: %s", model)
        return model

    def default_pro_model_name(self, default: str = "gemini-2.5-pro") -> str:
        model = os.getenv("GEMINI_PRO_MODEL", default).strip() or default
        logger.info("Using Gemini PRO model: %s", model)
        return model

    def chat_model(self, model: str, *, streaming: bool | None = None, **kwargs: Any):
        lower_model = (model or "").strip().lower()
        is_gen3_or_4 = "gemini-3" in lower_model or "gemini-4" in lower_model
        location = "global" if is_gen3_or_4 else resolve_vertex_location()
        params: dict[str, Any] = {
            "model": model,
            "credentials": vertex_credentials(),
            "project": resolve_gcp_project(),
            "location": location,
            "timeout": GEMINI_TIMEOUT_SECONDS,
            "max_retries": GEMINI_MAX_RETRIES,
        }
        if streaming is not None:
            params["streaming"] = streaming

        clean_kwargs = dict(kwargs)

        if is_gen3_or_4 and "thinking_budget" in clean_kwargs:
            budget = clean_kwargs.pop("thinking_budget")
            if "thinking_level" not in clean_kwargs and budget is not None:
                try:
                    b = int(budget)
                    clean_kwargs["thinking_level"] = "low" if b <= 4096 else ("medium" if b <= 16384 else "high")
                except (TypeError, ValueError):
                    pass

        if is_gen3_or_4 and "thinking_level" not in clean_kwargs:
            env_level = os.getenv("GEMINI_THINKING_LEVEL", "").strip().lower()
            if env_level in {"low", "medium", "high", "xhigh"}:
                clean_kwargs["thinking_level"] = env_level

        rf = clean_kwargs.pop("response_format", None)
        model_kwargs = clean_kwargs.get("model_kwargs")
        if isinstance(model_kwargs, dict):
            model_kwargs = dict(model_kwargs)
            rf_inner = model_kwargs.pop("response_format", None)
            rf = rf or rf_inner
            if model_kwargs:
                clean_kwargs["model_kwargs"] = model_kwargs
            else:
                clean_kwargs.pop("model_kwargs", None)

        if isinstance(rf, dict) and rf.get("type") == "json_object":
            params["response_mime_type"] = "application/json"
        elif isinstance(rf, str) and "json" in rf.lower():
            params["response_mime_type"] = "application/json"

        params.update(clean_kwargs)
        return ChatGoogleGenerativeAI(**params)


def _parse_json_object(text: str) -> dict[str, Any]:
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            raise
        return json.loads(match.group(0))
