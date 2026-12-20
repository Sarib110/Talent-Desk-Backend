from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

_LANGUAGE_CODES = {"ar": "ar-SA", "en": "en-US"}
_client = None


def _speech_client():
    global _client
    if _client is None:
        from google.cloud import speech

        from talentdesk.adapters.outbound.gcp_auth import get_credentials

        credentials, _ = get_credentials()
        _client = speech.SpeechClient(credentials=credentials)
    return _client


def transcribe(audio: bytes, lang: str = "en") -> str:
    from google.cloud import speech

    config = speech.RecognitionConfig(
        encoding=speech.RecognitionConfig.AudioEncoding.WEBM_OPUS,
        sample_rate_hertz=48000,
        language_code=_LANGUAGE_CODES.get(lang, _LANGUAGE_CODES["en"]),
    )
    try:
        response = _speech_client().recognize(config=config, audio=speech.RecognitionAudio(content=audio))
    except Exception as exc:
        logger.error("speech-to-text failed: %s", exc)
        return ""
    return " ".join(r.alternatives[0].transcript for r in response.results if r.alternatives).strip()
