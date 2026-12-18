"""Text to speech through OpenRouter's audio speech endpoint."""

import functools
import logging
import time
from http import HTTPStatus
from typing import Any

import requests

logger = logging.getLogger(__name__)

OPENROUTER_SPEECH_URL = "https://openrouter.ai/api/v1/audio/speech"
TTS_TIMEOUT_SECONDS = 180
TTS_ATTEMPTS = 4
TTS_BACKOFF_SECONDS = 10


class TTSError(Exception):
    """Speech could not be generated."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code

    @property
    def retryable(self) -> bool:
        """Whether trying again may succeed: a rate limit or a server error."""
        return (
            self.status_code == HTTPStatus.TOO_MANY_REQUESTS
            or (self.status_code or 0) >= HTTPStatus.INTERNAL_SERVER_ERROR
        )


class VoiceNotFoundError(TTSError):
    """The provider answered 404: the voice (or model) is gone."""


def _speak_once(  # noqa: PLR0913
    text: str,
    *,
    api_key: str,
    model: str,
    voice: str,
    provider_options: dict | None,
    session: requests.Session,
) -> bytes:
    body: dict[str, Any] = {
        "model": model,
        "input": text,
        "voice": voice,
        "response_format": "mp3",
    }
    if provider_options:
        body["provider"] = {"options": provider_options}
    response = session.post(
        OPENROUTER_SPEECH_URL,
        json=body,
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=TTS_TIMEOUT_SECONDS,
    )
    if response.status_code == HTTPStatus.NOT_FOUND:
        msg = f"TTS 404 for voice {voice}, model {model}: {response.text[:300]}"
        raise VoiceNotFoundError(msg, response.status_code)
    if not response.ok:
        msg = f"TTS HTTP {response.status_code}: {response.text[:300]}"
        raise TTSError(msg, response.status_code)
    if not response.headers.get("content-type", "").startswith("audio"):
        msg = f"TTS returned {response.headers.get('content-type')}, not audio"
        raise TTSError(msg)
    return response.content


def speak(  # noqa: PLR0913
    text: str,
    *,
    api_key: str,
    model: str,
    voice: str,
    provider_options: dict | None = None,
    session: requests.Session | None = None,
) -> bytes:
    """
    Speak ``text`` with ``voice`` and return mp3 bytes.

    Retries rate limits, server errors and network errors with a linear
    backoff. A 404 raises VoiceNotFoundError at once, so the caller can
    redo the whole video with a fallback voice.
    """
    session = session or requests.Session()
    call = functools.partial(
        _speak_once,
        text,
        api_key=api_key,
        model=model,
        voice=voice,
        provider_options=provider_options,
        session=session,
    )
    for attempt in range(1, TTS_ATTEMPTS):
        try:
            return call()
        except (TTSError, requests.RequestException) as error:
            # A 404 (VoiceNotFoundError) is not retryable, so it is raised at once.
            if isinstance(error, TTSError) and not error.retryable:
                raise
            logger.warning("TTS attempt %d failed: %s", attempt, error)
            time.sleep(TTS_BACKOFF_SECONDS * attempt)
    try:
        return call()
    except (TTSError, requests.RequestException) as error:
        logger.warning("TTS attempt %d failed: %s", TTS_ATTEMPTS, error)
        if isinstance(error, TTSError):
            raise
        msg = f"TTS request failed after {TTS_ATTEMPTS} attempts: {error}"
        raise TTSError(msg) from error
