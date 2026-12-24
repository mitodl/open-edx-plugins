"""Dubbing settings, with defaults for every key a deployment leaves out."""

from typing import Any

from django.conf import settings

DEFAULTS: dict[str, Any] = {
    "tts_model": "elevenlabs/eleven-v4-turbo",
    # BCP47 language code -> OpenRouter voice id.
    "voices": {"zh-Hans": "DowyQ68vDpgFYdWVGjc3"},
    # Used when the main voice is gone (404 from the provider).
    "fallback_voices": {"zh-Hans": "MI36FIkp9wRP7cpWKPTl"},
    # Provider options passed through to OpenRouter, per language. ElevenLabs
    # guesses the language unless told.
    "tts_provider_options": {"zh-Hans": {"elevenlabs": {"language_code": "zh"}}},
    "min_speed": 0.8,
    "max_speed": 1.3,
    "queue": "edx.cms.core.dubbing",
    # Polls and cleanups are seconds long; on the dubbing queue they would wait
    # behind every dub queued ahead of them (up to an hour each).
    "poll_queue": "edx.cms.core.default",
    "poll_seconds": 60,
    "storage_bucket": "",
    "storage_prefix": "media/dubbed-videos",
    # Base URL the encodings are served from (the LMS domain behind Fastly).
    # Empty means the bucket's own S3 URL.
    "public_base_url": "",
    "mediaconvert_region": "us-east-1",
    "mediaconvert_queue_arn": "",
    "mediaconvert_role_arn": "",
}


# COURSE_DUBBING keys a deployment must set; dubbing cannot run without them.
REQUIRED_SETTINGS = (
    "storage_bucket",
    "mediaconvert_queue_arn",
    "mediaconvert_role_arn",
)


# Keyed by language: a deployment adding a language keeps the built-in ones.
PER_LANGUAGE = ("voices", "fallback_voices", "tts_provider_options")


def dubbing_settings() -> dict:
    """Return COURSE_DUBBING merged over DEFAULTS, per language for voices."""
    overrides = getattr(settings, "COURSE_DUBBING", {})
    merged = {**DEFAULTS, **overrides}
    for key in PER_LANGUAGE:
        merged[key] = {**DEFAULTS[key], **overrides.get(key, {})}
    return merged


def openrouter_api_key() -> str:
    """Return the OpenRouter API key used for TTS."""
    return getattr(settings, "COURSE_DUBBING_OPENROUTER_API_KEY", "")


def config_error() -> str | None:
    """Say which required dubbing settings are not set, or None if all are."""
    conf = dubbing_settings()
    missing = [f"COURSE_DUBBING.{name}" for name in REQUIRED_SETTINGS if not conf[name]]
    if not openrouter_api_key():
        missing.append("COURSE_DUBBING_OPENROUTER_API_KEY")
    return (
        f"Dubbing is not configured; missing {', '.join(missing)}" if missing else None
    )
