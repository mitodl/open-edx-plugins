"""Constants for course translation utilities."""

import re

# LLM Provider names
PROVIDER_ANTHROPIC = "anthropic"
PROVIDER_AZURE = "azure"
PROVIDER_GEMINI = "gemini"
PROVIDER_MISTRAL = "mistral"
PROVIDER_OPENAI = "openai"

ENGLISH_LANGUAGE_CODE = "en"

# HTML/XML attribute translation policy
TRANSLATABLE_ATTRS_BASE = {
    "placeholder",
    "title",
    "aria-label",
    "alt",
    "label",
    "display_name",
}

# Stands in for a problem's expected answer while its text is translated, so
# the LLM never sees the word a learner has to type
ANSWER_PLACEHOLDER = "⟦{}⟧"

XML_FORMAT_ATTR = "format"

# A subtitle cue ends a sentence when its text ends with one of these marks,
# optionally followed by closing quotes or brackets. Covers Latin, CJK and Urdu.
SENTENCE_END_REGEX = r"[.!?;…。！？；۔؟][\"'”’)\]）」』]*$"  # noqa: RUF001

SENTENCE_END = re.compile(SENTENCE_END_REGEX)

# Smallest subtitle batch when batches are cut at sentence ends: below this a
# whole sentence no longer fits, so retries stop halving here.
MIN_SENTENCE_SUBTITLE_BATCH = 10
