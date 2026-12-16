"""LLM-based translation providers."""

import functools
import json
import logging
import re
import string
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Any

import srt
from azure.identity import DefaultAzureCredential, get_bearer_token_provider
from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from litellm import BadRequestError, RateLimitError, completion
from litellm.utils import UnsupportedParamsError
from openai import APIError

from ol_openedx_course_translations.utils.constants import (
    ANSWER_PLACEHOLDER,
    MIN_SENTENCE_SUBTITLE_BATCH,
    SENTENCE_END,
)
from ol_openedx_course_translations.utils.quality_report import Rating

from .base import TranslationProvider

logger = logging.getLogger(__name__)


# LLM error detection keywords
LLM_ERROR_KEYWORDS = [
    "token",
    "quota",
    "limit",
    "too large",
    "context_length_exceeded",
    "503",
    "timeout",
]

# LLM explanation phrases to filter from responses
LLM_EXPLANATION_KEYWORDS = [
    "here is",
    "here's",
    "translation:",
    "translated text:",
    "note:",
    "explanation:",
    "i have translated",
    "i've translated",
]
# Translation markers for structured responses
TRANSLATION_MARKER_START = ":::TRANSLATION_START:::"
TRANSLATION_MARKER_END = ":::TRANSLATION_END:::"

MAX_CHUNK_RETRIES = 3


# Rules 3-6 of the subtitle prompt. The cue-level rules translate each cue on
# its own; the sentence-level rules translate whole sentences that span cues
# and split them back over the same IDs, so word order follows the target
# language and the result can also be read aloud as a dub.
CUE_LEVEL_SUBTITLE_RULES = (
    "3. Each Target must translate ONLY its corresponding Source.\n"
    "4. Do NOT merge or shift content between IDs.\n"
    "5. If Source is a single word (e.g., 'Perfect.'), "
    "Target must be just that word translated.\n"
    "6. If Source is a sentence fragment, Target must be a fragment.\n"
)
SENTENCE_LEVEL_SUBTITLE_RULES = (
    "3. A sentence often spans several consecutive Sources. Translate each whole "
    "sentence naturally, with the word order of the target language, then split "
    "that translation across the same IDs in speaking order.\n"
    "4. Content may move between IDs of the SAME sentence, never into another "
    "sentence's IDs.\n"
    "5. Split only at natural phrase breaks, never inside a word or term. Every "
    "Target gets some text, roughly in proportion to its Source's length.\n"
    "6. End a Target with sentence-final punctuation only where its sentence "
    "ends.\n"
)


def sentence_level_subtitles_enabled() -> bool:
    """Whether subtitles are translated a whole sentence at a time."""
    return getattr(settings, "COURSE_TRANSLATIONS_SENTENCE_LEVEL_SUBTITLES", True)


def subtitle_batch_end(
    subtitle_list: list[srt.Subtitle], start: int, batch_size: int
) -> int:
    """
    Return the index one past the last cue of the batch starting at ``start``.

    With sentence-level subtitles the batch is cut back to the last cue that
    ends a sentence, so no sentence is split between two LLM calls. If no cue
    in the batch ends a sentence (e.g. captions without punctuation), the batch
    is cut at ``batch_size`` anyway.
    """
    end = min(start + batch_size, len(subtitle_list))
    if end == len(subtitle_list) or not sentence_level_subtitles_enabled():
        return end
    for index in range(end - 1, start - 1, -1):
        if SENTENCE_END.search((subtitle_list[index].content or "").strip()):
            return index + 1
    return end


# Validation reviews a whole document in one call, so it needs a longer timeout
VALIDATION_TIMEOUT = 90

# Benchmark timeouts. Judging sends a whole document (or a shortlist of them)
# and gets a short JSON reply back, so it is bounded well below the configured
# LITE_LLM_REQUEST_TIMEOUT (300s, or Mistral's 600s override): a judge that
# hangs holds a worker slot for the duration.
SCORING_TIMEOUT = 120
RANKING_TIMEOUT = 180

# litellm forwards this to the provider client, which otherwise retries twice
# on its own — turning one 90s timeout into a 4.5 minute wait. The benchmark
# would rather fail a call once and report it than retry silently, so it opts
# out; translate_course keeps the client default.
NO_CLIENT_RETRIES = 0

# Translation wants the most deterministic output a model will give us.
TRANSLATION_TEMPERATURE = 0.0

# Reasoning models (OpenAI o-series, some gpt-5 configurations) accept only
# their default temperature of 1 and reject anything else.
FALLBACK_TEMPERATURE = 1.0

# Newer Claude models removed the parameter outright rather than restricting
# its values, so they reject the fallback too and must be sent no temperature.
OMIT_TEMPERATURE = None

# Gemini 3 accepts a temperature below 1.0 without complaint and then behaves
# badly on it: litellm's own warning is that it "can cause infinite loops,
# degraded reasoning performance, and failure on complex tasks". Observed as
# whole-document validation calls hanging until they timed out, while the small
# chunked translation calls at 0.0 succeeded. So Gemini asks for 1.0 up front
# rather than relying on a rejection to find out.
GEMINI_TEMPERATURE = 1.0

# (model name, requested temperature) -> the option that model actually
# accepts, OMIT_TEMPERATURE meaning "send none". Populated the first time a
# model rejects the requested value, so the probing is paid once per process
# instead of once per request. Deliberately process-wide: the answer depends
# on the model and on what was asked for, not on which provider instance
# asked. The requested temperature is part of the key so that a provider
# configured with a non-default temperature still gets to try its own value
# rather than inheriting a fallback another instance negotiated.
_MODEL_TEMPERATURES: dict[tuple[str, float], float | None] = {}

# litellm rejects some models locally while mapping parameters
# (UnsupportedParamsError), and lets others through to the provider, which
# returns a 400 (BadRequestError). Both are caught below so any
# litellm-supported model gets the same fallback treatment without us
# maintaining a list of which models have a temperature floor.
_TEMPERATURE_REJECTION_ERRORS = (UnsupportedParamsError, BadRequestError)


class EmptyCompletionError(RuntimeError):
    """
    A reply with no content, or only whitespace: a refusal or a length cut-off.

    Not a ValueError, which the plain-text path turns into the English source.
    """


AZURE_COGNITIVE_SERVICES_SCOPE = "https://cognitiveservices.azure.com/.default"


@functools.cache
def get_azure_token_provider() -> Callable[[], str]:
    """
    Return the process-wide Entra ID bearer token provider for Azure OpenAI.

    DefaultAzureCredential resolves to WorkloadIdentityCredential in the cluster
    (from the AZURE_CLIENT_ID, AZURE_TENANT_ID and AZURE_FEDERATED_TOKEN_FILE
    env vars on the pod) and to AzureCliCredential on a laptop after
    ``az login``. Built on first use rather
    than at import so a Celery prefork child builds its own instead of
    inheriting one from the parent. The provider caches the token and refreshes
    it shortly before expiry.
    """
    return get_bearer_token_provider(
        DefaultAzureCredential(), AZURE_COGNITIVE_SERVICES_SCOPE
    )


# Quality benchmarking: judges score each criterion on this scale, and rank
# shortlisted candidates against each other. See CONTEXT.md for the vocabulary.
RATING_CRITERIA = ("accuracy", "fluency", "terminology")
MIN_RATING = 1
MAX_RATING = 10
MAX_JUSTIFICATION_CHARS = 300
COMPARATIVE_LABELS = string.ascii_uppercase


def extract_json_object(text: str) -> dict:
    """
    Parse the JSON object out of a judge reply.

    Tolerates what models actually emit around it: the response markers, a
    ```json fence, or a sentence either side.
    """
    start = text.find(TRANSLATION_MARKER_START)
    end = text.find(TRANSLATION_MARKER_END)
    if start != -1 and end != -1 and start < end:
        text = text[start + len(TRANSLATION_MARKER_START) : end]

    first = text.find("{")
    if first == -1:
        msg = "no JSON object in judge response"
        raise ValueError(msg)
    # raw_decode stops at the end of the object instead of guessing where it
    # ends, so a closing brace anywhere in the prose after it — "hope that
    # helps :}" — no longer costs the judge its scoring pass.
    value, end = json.JSONDecoder().raw_decode(text, first)
    # A model that posts a draft rating and then revises it leaves two objects.
    # Silently taking the first would score the draft, and a wrong score that
    # looks right is the one failure this whole command exists to avoid.
    second = text.find("{", end)
    if second != -1:
        try:
            json.JSONDecoder().raw_decode(text, second)
        except json.JSONDecodeError:
            return value
        msg = "more than one JSON object in judge response"
        raise ValueError(msg)
    return value


def _load_json_object(raw: str) -> dict:
    try:
        parsed = extract_json_object(raw)
    except json.JSONDecodeError as error:
        msg = f"unparseable judge response: {error}"
        raise ValueError(msg) from error
    return parsed


def _require_int(value: Any, field: str, low: int, high: int) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or value != int(value)
    ):
        msg = f"{field}={value!r} is not an integer"
        raise ValueError(msg)
    if not low <= int(value) <= high:
        msg = f"{field}={value!r} is outside {low}-{high}"
        raise ValueError(msg)
    return int(value)


def parse_rating_response(raw: str) -> Rating:
    """
    Read one judge's scores for a single candidate.

    Raises ValueError on anything that cannot be trusted, so the caller can
    drop that rating rather than average a malformed one.
    """
    parsed = _load_json_object(raw)
    scores = {
        criterion: _require_int(
            parsed.get(criterion), criterion, MIN_RATING, MAX_RATING
        )
        for criterion in RATING_CRITERIA
    }
    return Rating(
        scores=scores,
        justification=str(parsed.get("justification", ""))[:MAX_JUSTIFICATION_CHARS],
    )


def parse_ranking_response(raw: str, labels: list[str]) -> dict[str, int]:
    """
    Read one judge's ranking of the shortlisted candidates.

    Every label sent must come back exactly once, and no others: a judge that
    invented a label did not understand the comparison, so the whole reply is
    rejected rather than partially used.
    """
    ranks = _load_json_object(raw).get("ranks")
    if not isinstance(ranks, dict):
        msg = "judge response has no 'ranks' object"
        raise ValueError(msg)  # noqa: TRY004 — bad data, not a caller type error

    unknown = sorted(set(ranks) - set(labels))
    if unknown:
        msg = f"ranks for unknown label(s) {unknown} (sent: {labels})"
        raise ValueError(msg)
    missing = [label for label in labels if label not in ranks]
    if missing:
        msg = f"no rank for label(s) {missing}"
        raise ValueError(msg)

    return {
        label: _require_int(ranks[label], f"rank[{label}]", 1, len(labels))
        for label in labels
    }


class LLMProvider(TranslationProvider):
    """
    Base class for LLM-based providers.

    Important behavior:
    - For HTML/XML inputs, this class must NEVER send raw markup to the LLM.
      It uses HtmlXmlTranslationHelper to extract safe, small units (text nodes,
      allowlisted attribute VALUES and single dropdown options), batch-translates
      them, and reinserts them into the existing DOM without changing structure.
    - For plain text inputs, it uses structured prompting with markers.
    """

    def __init__(  # noqa: PLR0913, PLR0917
        self,
        primary_api_key: str,
        model_name: str,
        litellm_timeout: int = settings.LITE_LLM_REQUEST_TIMEOUT,
        srt_batch_size: int = 50,
        max_chunk_retries: int = MAX_CHUNK_RETRIES,
        temperature: float = TRANSLATION_TEMPERATURE,
    ):
        """
        Initialize LLM provider with API key and model name.

        Args:
            primary_api_key: API key for the LLM service
            model_name: Name of the LLM model to use
            litellm_timeout: Request timeout in seconds
            srt_batch_size: Batch size for subtitle translation
            max_chunk_retries: Attempts per chunk before giving up on it
            temperature: Sampling temperature asked of the model
        """
        super().__init__(primary_api_key)
        self.model_name = model_name
        self.litellm_timeout = litellm_timeout
        self.srt_batch_size = srt_batch_size
        self.max_chunk_retries = max_chunk_retries
        self.temperature = temperature
        self._translation_cache: OrderedDict[tuple[str, str], str] = OrderedDict()

    def _cache_get(self, target_language: str, text: str) -> str | None:
        return self._translation_cache.get((target_language, text))

    def _cache_set(self, target_language: str, text: str, translated: str) -> None:
        key = (target_language, text)
        self._translation_cache[key] = translated
        # simple LRU eviction
        max_entries = getattr(settings, "LLM_TRANSLATION_CACHE_MAX_ENTRIES", 5000)
        while len(self._translation_cache) > max_entries:
            self._translation_cache.popitem(last=False)

    def _load_glossary_into_prompt(
        self,
        system_prompt: str,
        glossary_directory: str,
        target_language: str,
        *,
        subtitle_list: list[srt.Subtitle] | None = None,
    ) -> str:
        """
        Load glossary terms into the system prompt.
        """
        from ol_openedx_course_translations.utils.course_translations import (  # noqa: PLC0415
            filter_glossary_for_subtitles,
            format_glossary_for_prompt,
            load_glossary,
            load_glossary_dict,
        )

        if subtitle_list:
            glossary_dict = load_glossary_dict(target_language, glossary_directory)
            filtered = filter_glossary_for_subtitles(subtitle_list, glossary_dict)
            glossary_terms = format_glossary_for_prompt(filtered)
        else:
            # Fallback to previous behavior if subtitles aren't provided.
            glossary_terms = load_glossary(target_language, glossary_directory)

        if glossary_terms:
            system_prompt += (
                f"\nGLOSSARY TERMS (use these translations):\n{glossary_terms}\n"
            )
        return system_prompt

    def _extra_subtitle_rules(self) -> str:
        """
        Rules appended after rule 8, for a provider that needs one.

        Empty for every provider whose subtitle prompt is the shared one.
        """
        return ""

    def _get_subtitle_system_prompt(
        self,
        target_language: str,
        glossary_directory: str | None = None,
        *,
        subtitle_list: list[srt.Subtitle] | None = None,
    ) -> str:
        """
        Generate system prompt for subtitle translation.

        Includes only glossary terms that actually appear in the subtitle content
        (if subtitle_list is provided).

        Args:
            target_language: Target language code
            glossary_directory: Path to glossary directory (optional)
            subtitle_list: List of subtitle objects (optional)

        Returns:
            System prompt string for subtitle translation
        """
        target_language_display_name = (
            settings.COURSE_TRANSLATIONS_SUPPORTED_LANGUAGES.get(
                target_language, target_language
            )
        )

        rules = (
            SENTENCE_LEVEL_SUBTITLE_RULES
            if sentence_level_subtitles_enabled()
            else CUE_LEVEL_SUBTITLE_RULES
        )
        # V1
        system_prompt = (
            f"You are a professional subtitle translator. "
            f"Translate English subtitles to {target_language_display_name} ({target_language}).\n\n"
            "INPUT FORMAT:\n"
            "Source [ID]: <srt_text>English text</srt_text>\n"
            "Target [ID]: \n\n"
            "OUTPUT FORMAT - Fill in each Target line:\n"
            "Source [ID]: <srt_text>English text</srt_text>\n"
            "Target [ID]: <srt_text>Translated text</srt_text>\n\n"
            "CRITICAL RULES:\n"
            "1. Fill in EVERY Target [ID] line with the translation.\n"
            "2. Wrap ALL translations in <srt_text></srt_text> tags.\n"
            f"{rules}"
            "7. Keep proper nouns, brand names, and acronyms unchanged.\n"
            "8. Maintain 1:1 mapping - every Source gets exactly one Target.\n"
            f"{self._extra_subtitle_rules()}"
        )

        #######################################################################
        # NOTE: We created these 2 variants of the subtitle system prompt to experiment
        # with more detailed instructions, run against OpenAI. As of Feb 2026 the
        # generated translations were with human reviewers and the results were being
        # evaluated; they now live here because the prompt is shared by every provider.
        # Restoring one now replaces the prompt for all four providers, not just
        # the one the experiment was run against. Both variants also predate
        # _extra_subtitle_rules, so as written they drop Mistral's rule 9: V1
        # is still built first, so the hook is still called and its rule just
        # discarded — nothing at either site reads as broken.
        #######################################################################

        # The directive below is file-scoped, not block-scoped: placed anywhere
        # it disables these rules for the whole module, so commented-out code
        # elsewhere in this file is unchecked too.
        # ruff: noqa: ERA001, E501
        # V2
        # system_prompt = (
        #     f"You are an expert subtitle translator. Translate English subtitles to {target_language_display_name}.\n\n"
        #     "GUIDELINES:\n"
        #     "1. Idiomatic Flow: Prioritize natural, spoken phrasing over literal translation.\n"
        #     "2. Brevity: Keep translations concise for reading speed.\n"
        #     "3. Preservation: Do NOT translate proper nouns, brand names, or technical codes.\n"
        #     "4. Tone: Match the source (e.g., fragments must remain fragments).\n\n"
        #     "TECHNICAL RULES:\n"
        #     "1. 1:1 Mapping: Every Source [ID] must have exactly one Target [ID]. No merging or skipping.\n"
        #     "2. Tagging: Wrap ALL translations in <srt_text></srt_text> tags.\n"
        #     "3. Structure: Maintain the exact Source/Target ID format provided.\n\n"
        #     "INPUT:\n"
        #     "Source [ID]: <srt_text>English text</srt_text>\n"
        #     "Target [ID]: "
        # )

        # V3
        # system_prompt = (
        #     f"You are a professional audiovisual translator specializing in academic content. "
        #     f"Translate English subtitles to {target_language_display_name}.\n\n"
        #     "GUIDELINES:\n"
        #     "1. Persona: Use the tone of a professional university lecturer—natural and engaging, yet authoritative. "
        #     "Use 'dictar' for teaching a course where appropriate.\n"
        #     "2. Subtitle Economy: Prioritize brevity and reading speed. Remove linguistic fillers while retaining meaning.\n"
        #     "3. Grammatical Precision: Adhere to RAE standards (e.g., prefixes like 'super-' must be joined to the root word: 'superconfuso').\n"
        #     "4. Natural Syntax: Use 'Me llamo' instead of 'Mi nombre es' and 'Llevo [tiempo] + gerund' for ongoing actions.\n\n"
        #     "TECHNICAL RULES:\n"
        #     "1. Constraints: 1:1 mapping for IDs. Do NOT translate proper nouns (EECS, Python, Ana Bell) or technical codes.\n"
        #     "2. Format: Wrap ALL translations in <srt_text></srt_text> tags. Maintain the exact Source/Target ID format.\n\n"
        #     "INPUT:\n"
        #     "Source [ID]: <srt_text>English text</srt_text>\n"
        #     "Target [ID]: "
        # )

        if glossary_directory:
            system_prompt = self._load_glossary_into_prompt(
                system_prompt,
                glossary_directory,
                target_language,
                subtitle_list=subtitle_list,
            )
        return system_prompt

    def _get_text_system_prompt(
        self,
        target_language: str,
        glossary_directory: str | None = None,
    ) -> str:
        """
        Generate system prompt for text/HTML/XML translation.

        Creates detailed prompts with rules for text translation,
        including glossary terms if provided.

        Args:
            target_language: Target language code
            glossary_directory: Path to glossary directory (optional)

        Returns:
            System prompt string for text translation
        """
        from ol_openedx_course_translations.utils.course_translations import (  # noqa: PLC0415
            load_glossary,
        )

        target_language_display_name = (
            settings.COURSE_TRANSLATIONS_SUPPORTED_LANGUAGES.get(
                target_language, target_language
            )
        )

        system_prompt = (
            f"Translate the following English text to "
            f"{target_language_display_name} ({target_language}).\n\n"
            f"OUTPUT FORMAT (exactly):\n"
            f"{TRANSLATION_MARKER_START}\n"
            "Your translated text here\n"
            f"{TRANSLATION_MARKER_END}\n\n"
            "GENERAL TRANSLATION RULES:\n"
            "1. Output ONLY the translation between the markers.\n"
            "2. Maintain the original formatting, spacing, line breaks, and indentation.\n"
            "3. Keep proper nouns, brand names, acronyms, and product names unchanged.\n"
            "4. Do NOT include explanations, notes, or commentary.\n"
            f"5. Keep placeholders like {ANSWER_PLACEHOLDER.format(0)} exactly as "
            "they are, where they fit in the translated sentence.\n"
        )

        if glossary_directory:
            glossary_terms = load_glossary(target_language, glossary_directory)
            if glossary_terms:
                system_prompt += (
                    f"\nGLOSSARY TERMS (use these translations):\n{glossary_terms}\n"
                )

        return system_prompt

    def _parse_structured_response(
        self, llm_response_text: str, original_subtitle_batch: list[srt.Subtitle]
    ) -> list[srt.Subtitle]:
        """
        Parse the structured response and map back to original blocks.

        Extracts translated content from LLM response using ID markers and maps
        back to original subtitle objects preserving timestamps.

        Args:
            llm_response_text: Raw response text from LLM
            original_subtitle_batch: Original subtitle batch for reference

        Returns:
            List of parsed subtitle objects with translations
        """
        parsed_subtitle_list = []

        # Parse Target [ID]: <srt_text>text</srt_text> patterns (supports multi-line)
        pattern = r"Target\s*\[(\d+)\]:\s*<srt_text>(.*?)</srt_text>"
        matches = re.findall(pattern, llm_response_text, re.DOTALL)

        translation_map = {}
        for match in matches:
            cue_id = str(match[0])
            text = match[1].strip()
            translation_map[cue_id] = text

        # Map translations back to original subtitles
        for original_subtitle in original_subtitle_batch:
            subtitle_id_key = str(original_subtitle.index)
            if subtitle_id_key in translation_map:
                parsed_subtitle_list.append(
                    srt.Subtitle(
                        index=original_subtitle.index,
                        start=original_subtitle.start,
                        end=original_subtitle.end,
                        content=translation_map[subtitle_id_key],
                    )
                )
            else:
                logger.warning(
                    "Block %s missing in translation response. Leaving empty.",
                    subtitle_id_key,
                )
                parsed_subtitle_list.append(
                    srt.Subtitle(
                        index=original_subtitle.index,
                        start=original_subtitle.start,
                        end=original_subtitle.end,
                        content="",
                    )
                )

        return parsed_subtitle_list

    def _parse_text_response(self, llm_response_text: str) -> str:
        """
        Parse the structured text translation response.

        Extracts translated content between translation markers, filtering out
        explanations and metadata.

        Args:
            llm_response_text: Raw response text from LLM

        Returns:
            Cleaned translated text
        """
        # Try to extract content between markers
        start_idx = llm_response_text.find(TRANSLATION_MARKER_START)
        end_idx = llm_response_text.find(TRANSLATION_MARKER_END)

        if start_idx != -1 and end_idx != -1 and start_idx < end_idx:
            # Extract content between markers
            translated_content = llm_response_text[
                start_idx + len(TRANSLATION_MARKER_START) : end_idx
            ]
            return translated_content.strip()

        # Fallback: if markers not found, try to extract without explanation
        lines = llm_response_text.split("\n")
        filtered_lines = []
        skip_explanation = False

        for line in lines:
            lower_line = line.lower().strip()
            # Skip lines that look like explanations
            if any(phrase in lower_line for phrase in LLM_EXPLANATION_KEYWORDS):
                skip_explanation = True
                continue

            # If we hit the translation markers in any form, start including
            if TRANSLATION_MARKER_START.lower() in lower_line:
                skip_explanation = False
                continue

            if TRANSLATION_MARKER_END.lower() in lower_line:
                break

            if not skip_explanation and line.strip():
                filtered_lines.append(line)

        result = "\n".join(filtered_lines).strip()

        # If we still have no result, return the original response
        return result if result else llm_response_text.strip()

    def _completion_auth_kwargs(self) -> dict[str, Any]:
        """Return the litellm ``completion`` arguments that authenticate the call."""
        return {"api_key": self.primary_api_key}

    def _call_llm(
        self, system_prompt: str, user_content: str, **additional_kwargs: Any
    ) -> str:
        """
        Call the LLM API with system and user prompts.

        Args:
            system_prompt: System prompt defining LLM behavior
            user_content: User content to translate
            **additional_kwargs: Additional arguments for the API call

        Returns:
            LLM response content as string
        """
        llm_messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]
        timeout = additional_kwargs.pop("timeout", self.litellm_timeout)

        cache_key = (self.model_name, self.temperature)
        if cache_key in _MODEL_TEMPERATURES:
            attempts: list[float | None] = [_MODEL_TEMPERATURES[cache_key]]
        else:
            # dict.fromkeys keeps order and drops a duplicate rung, so a
            # provider already asking for the fallback value does not probe it
            # twice before omitting the parameter.
            attempts = list(
                dict.fromkeys(
                    [self.temperature, FALLBACK_TEMPERATURE, OMIT_TEMPERATURE]
                )
            )

        for index, temperature in enumerate(attempts):
            call_kwargs = dict(additional_kwargs)
            if temperature is not OMIT_TEMPERATURE:
                call_kwargs["temperature"] = temperature
            try:
                llm_response = completion(
                    model=self.model_name,
                    messages=llm_messages,
                    **self._completion_auth_kwargs(),
                    timeout=timeout,
                    **call_kwargs,
                )
            except _TEMPERATURE_REJECTION_ERRORS as error:
                is_last_attempt = index == len(attempts) - 1
                if is_last_attempt or "temperature" not in str(error).lower():
                    raise
                logger.warning(
                    "%s rejected temperature=%s; trying the next option.",
                    self.model_name,
                    temperature,
                )
                continue

            _MODEL_TEMPERATURES[cache_key] = temperature
            content = (llm_response.choices[0].message.content or "").strip()
            if not content:
                msg = f"{self.model_name} returned no content"
                raise EmptyCompletionError(msg)
            return content

        # Unreachable: the final attempt either returns or re-raises.
        msg = f"temperature negotiation exhausted for {self.model_name}"
        raise RuntimeError(msg)

    def _translate_plain_text_unit(
        self,
        text: str,
        target_language: str,
        glossary_directory: str | None,
    ) -> str:
        cached = self._cache_get(target_language, text)
        if cached is not None:
            return cached

        system_prompt = self._get_text_system_prompt(
            target_language, glossary_directory
        )
        llm_response = self._call_llm(system_prompt, text)
        translated = self._parse_text_response(llm_response)
        self._cache_set(target_language, text, translated)
        return translated

    def _batch_translate_units(  # noqa: C901, PLR0912, PLR0915
        self,
        units: list[str],
        target_language: str,
        glossary_directory: str | None,
    ) -> list[str]:
        """
        Batch translate multiple short strings via a single LLM request.

        Safety properties:
        - Only plain strings are sent (no HTML/XML).
        - Inputs are labeled with stable numeric IDs; outputs are parsed back by ID.
        - If an ID is missing from the response, the corresponding unit
        is left unchanged.

        Performance properties:
        - De-duplicates identical strings within the batch.
        - Uses an in-process LRU cache keyed by (target_language, text).
        """
        from ol_openedx_course_translations.utils.course_translations import (  # noqa: PLC0415
            load_glossary,
        )

        # De-dupe (preserve order for stable output)
        uniq: list[str] = []
        index_map: list[int] = []
        seen: dict[str, int] = {}
        for u in units:
            cached = self._cache_get(target_language, u)
            if cached is not None:
                # encode cached via negative index sentinel
                seen.setdefault(u, -1)
            if u in seen and seen[u] >= 0:
                index_map.append(seen[u])
                continue
            seen[u] = len(uniq)
            index_map.append(seen[u])
            uniq.append(u)

        # Prepare results array for uniq
        uniq_out: list[str | None] = [None] * len(uniq)
        # fill from cache
        for i, u in enumerate(uniq):
            cached = self._cache_get(target_language, u)
            if cached is not None:
                uniq_out[i] = cached

        max_units = getattr(settings, "LLM_HTMLXML_MAX_UNITS_PER_REQUEST", 40)
        max_chars_req = getattr(settings, "LLM_HTMLXML_MAX_CHARS_PER_REQUEST", 6000)
        max_chars_unit = getattr(settings, "LLM_HTMLXML_MAX_CHARS_PER_UNIT", 800)

        # helper to chunk remaining indices
        pending_indices = [i for i, v in enumerate(uniq_out) if v is None]

        def make_payload(chunk_idxs: list[int]) -> str:
            parts: list[str] = []
            for idx in chunk_idxs:
                s = uniq[idx]
                # safety cap per unit (prefer correctness over truncation;
                # fallback to single-unit call)
                if len(s) > max_chars_unit:
                    continue
                parts.append(f":::{idx}:::")
                parts.append(s)
                parts.append("")
            return "\n".join(parts)

        # Prompt specifically for batches of plain strings
        target_language_display_name = (
            settings.COURSE_TRANSLATIONS_SUPPORTED_LANGUAGES.get(
                target_language, target_language
            )
        )
        system_prompt = (
            f"You are a professional translator. "
            f"Translate English to {target_language_display_name} ({target_language}).\n\n"
            "INPUT FORMAT:\n"
            ":::ID:::\n"
            "Text\n\n"
            "OUTPUT FORMAT (exactly):\n"
            ":::ID:::\n"
            "Translated text\n\n"
            "RULES:\n"
            "1. Preserve ALL :::ID::: markers exactly.\n"
            "2. Do not add extra IDs.\n"
            "3. Output only the translations (no explanations).\n"
            "4. Preserve whitespace inside each string as much as possible.\n"
            f"5. Keep placeholders like {ANSWER_PLACEHOLDER.format(0)} exactly as "
            "they are, where they fit in the translated sentence.\n"
        )
        if glossary_directory:
            glossary_terms = load_glossary(target_language, glossary_directory)
            if glossary_terms:
                system_prompt += (
                    f"\nGLOSSARY TERMS (use these translations):\n{glossary_terms}\n"
                )

        id_pattern = re.compile(r":::(\d+):::\s*(.*?)(?=:::\d+:::|$)", re.DOTALL)

        cursor = 0
        while cursor < len(pending_indices):
            chunk: list[int] = []
            approx_chars = 0
            while cursor < len(pending_indices) and len(chunk) < max_units:
                idx = pending_indices[cursor]
                s = uniq[idx]
                if len(s) > max_chars_unit:
                    # translate oversized unit alone (still as plain text)
                    break
                addition = len(s) + 16
                if chunk and (approx_chars + addition) > max_chars_req:
                    break
                chunk.append(idx)
                approx_chars += addition
                cursor += 1

            # Oversized: fallback to per-unit (still cached)
            if not chunk:
                idx = pending_indices[cursor]
                uniq_out[idx] = self._translate_plain_text_unit(
                    uniq[idx], target_language, glossary_directory
                )
                cursor += 1
                continue

            user_payload = make_payload(chunk)
            llm_text = self._call_llm(system_prompt, user_payload)

            matches = id_pattern.findall(llm_text)
            parsed_translations: dict[int, str] = {
                int(match_id): match_text.strip() for match_id, match_text in matches
            }

            for idx in chunk:
                translated = parsed_translations.get(idx)
                if translated is None:
                    # conservative fallback: keep original
                    # to avoid breaking DOM semantics
                    translated = uniq[idx]
                uniq_out[idx] = translated
                self._cache_set(target_language, uniq[idx], translated)

        # Map back to original units
        out: list[str] = []
        for orig, uniq_idx in zip(units, index_map, strict=True):
            cached = self._cache_get(target_language, orig)
            if cached is not None:
                out.append(cached)
            else:
                out.append(uniq_out[uniq_idx] or orig)
        return out

    def detect_blank_cues(self, original, translated) -> list[int]:
        """
        Detect blank translations in subtitle cues.

        Args:
            original: List of original subtitle objects
            translated: List of translated subtitle objects

        Returns:
            List of indices of cues with blank translations
        """
        blank_cue_indices = []
        prev_blank = False
        for orig, trans in zip(original, translated):
            is_blank = orig.content.strip() and not trans.content.strip()
            if is_blank:
                if prev_blank:
                    blank_cue_indices.append(orig.index)
                prev_blank = True
            else:
                prev_blank = False
        return blank_cue_indices

    def translate_subtitles(
        self,
        subtitle_list: list[srt.Subtitle],
        target_language: str,
        glossary_directory: str | None = None,
    ) -> list[srt.Subtitle]:
        """
        Translate subtitles using direct ID-based approach.

        Attempts to translate entire file at once, progressively reducing
        batch size on failure (max 3 attempts). Falls back to two-stage
        pipeline only for very large files that exceed context limits.

        Args:
            subtitle_list: List of subtitle objects to translate
            target_language: Target language code
            glossary_directory: Path to glossary directory (optional)

        Returns:
            List of translated subtitle objects
        """
        if not subtitle_list:
            return []

        # Check if any subtitle has content
        has_content = any(s.content and s.content.strip() for s in subtitle_list)
        if not has_content:
            logger.warning("Empty transcript - returning original subtitles")
            return subtitle_list

        # Use direct ID-based translation (more reliable for structure preservation)
        logger.info(
            "Translating %d subtitles...",
            len(subtitle_list),
        )

        return self._translate_subtitle_list(
            subtitle_list, target_language, glossary_directory
        )

    def _translate_subtitle_list(
        self,
        subtitle_list: list[srt.Subtitle],
        target_language: str,
        glossary_directory: str | None = None,
    ) -> list[srt.Subtitle]:
        """
        Translate subtitles using structured block format.

        Uses Source/Target block format for reliable 1:1 mapping. Starts by
        attempting to translate the entire file at once, then progressively
        reduces batch size on failure (context errors or blank translations).

        Args:
            subtitle_list: List of subtitle objects to translate
            target_language: Target language code
            glossary_directory: Path to glossary directory (optional)

        Returns:
            List of translated subtitle objects
        """
        max_attempts = self.max_chunk_retries
        batch_size = min(len(subtitle_list), self.srt_batch_size)
        for attempt in range(1, max_attempts + 1):
            logger.info(
                "  Attempt %d/%d: translating %d subtitles (batch_size=%d)...",
                attempt,
                max_attempts,
                len(subtitle_list),
                batch_size,
            )

            try:
                translated_subtitle_list = []
                current_index = 0
                has_blanks = False

                while current_index < len(subtitle_list):
                    batch_end = subtitle_batch_end(
                        subtitle_list, current_index, batch_size
                    )
                    subtitle_batch = subtitle_list[current_index:batch_end]
                    system_prompt = self._get_subtitle_system_prompt(
                        target_language,
                        glossary_directory,
                        subtitle_list=subtitle_batch,
                    )

                    payload_parts = []
                    for s in subtitle_batch:
                        payload_parts.append(
                            f"Source [{s.index}]: <srt_text>{s.content}</srt_text>"
                        )
                        payload_parts.append(f"Target [{s.index}]: ")
                    user_payload = "\n".join(payload_parts)

                    llm_response_text = self._call_llm(system_prompt, user_payload)
                    translated_batch = self._parse_structured_response(
                        llm_response_text, subtitle_batch
                    )

                    # Check for blank translations, allow 1 blank but not 2 in a row
                    blank_cues = self.detect_blank_cues(
                        subtitle_batch, translated_batch
                    )
                    if blank_cues:
                        has_blanks = True
                        logger.warning(
                            " ❌ 2 Blank translations detected in a row for cues: %s",
                            blank_cues,
                        )

                    translated_subtitle_list.extend(translated_batch)
                    current_index = batch_end

                # If no blanks, we're done
                if not has_blanks:
                    logger.info("  ✓ Translation complete with no blank cues.")
                    return translated_subtitle_list

                # Had blanks - if more attempts remain, reduce batch size and retry
                blank_cue_indices = self.detect_blank_cues(
                    subtitle_list, translated_subtitle_list
                )

                if attempt < max_attempts:
                    batch_size = self._smaller_subtitle_batch(batch_size)
                    logger.warning(
                        "  %d 2 blank cues detected in a row: %s. Reducing batch size to %d...",
                        len(blank_cue_indices),
                        blank_cue_indices,
                        batch_size,
                    )
                    continue
                else:
                    # Final attempt still had blanks - return what we have
                    logger.warning(
                        "  Final attempt still has %d blank cues: %s",
                        len(blank_cue_indices),
                        blank_cue_indices,
                    )
                    return translated_subtitle_list

            except (RateLimitError, SoftTimeLimitExceeded):
                # Both would match "limit" below, but a smaller batch helps
                # neither: leave a 429 to the task retry, and stop at the time
                # limit. A Timeout still halves: a smaller batch may finish.
                raise
            except Exception as llm_error:
                error_message = str(llm_error).lower()
                is_context_error = any(kw in error_message for kw in LLM_ERROR_KEYWORDS)

                if is_context_error and attempt < max_attempts:
                    batch_size = self._smaller_subtitle_batch(batch_size)
                    logger.warning(
                        "  Error: %s. Reducing batch size to %d and retrying...",
                        llm_error,
                        batch_size,
                    )
                    continue
                else:
                    raise

        return translated_subtitle_list

    @staticmethod
    def _smaller_subtitle_batch(batch_size: int) -> int:
        """
        Halve a subtitle batch for a retry.

        Sentence-level batches stop at MIN_SENTENCE_SUBTITLE_BATCH, since a
        whole sentence no longer fits in fewer cues.
        """
        floor = (
            min(batch_size, MIN_SENTENCE_SUBTITLE_BATCH)
            if sentence_level_subtitles_enabled()
            else 1
        )
        return max(floor, batch_size // 2)

    def translate_text(
        self,
        source_text: str,
        target_language: str,
        tag_handling: str | None = None,
        glossary_directory: str | None = None,
    ) -> str:
        """
        Translate text using LLM.

        Handles plain text, HTML, and XML content with appropriate prompting.

        Args:
            source_text: Text to translate
            target_language: Target language code
            tag_handling: How to handle XML/HTML tags (not used for LLM)
            glossary_directory: Path to glossary directory (optional)

        Returns:
            Translated text
        """
        from ol_openedx_course_translations.utils.course_translations import (  # noqa: PLC0415
            HtmlXmlTranslationHelper,
            looks_like_markup,
        )

        if not source_text or not source_text.strip():
            return source_text

        # DOM-aware path for HTML/XML: extract -> batch translate strings -> reinsert
        # Require an actual tag-like pattern to avoid false
        # positives on plain text containing < >
        if looks_like_markup(source_text):
            try:
                helper = HtmlXmlTranslationHelper(is_xml=(tag_handling == "xml"))
                root, units, refs = helper.extract_units(source_text)
                if not units:
                    return source_text

                translated_units = self._batch_translate_units(
                    units, target_language, glossary_directory
                )
                root = helper.apply_translations(root, refs, translated_units)
                return helper.serialize(root)
            except (APIError, EmptyCompletionError, SoftTimeLimitExceeded):
                # The fallback below is for parsing; a failed call must not ship
                # the English source.
                raise
            except Exception as e:  # noqa: BLE001
                # Safety first: if parsing/reinsertion fails, return original
                # rather than risk broken markup
                logger.warning(
                    "HTML/XML unit translation failed; returning original. Error: %s",
                    e,
                )
                return source_text

        # Plain text path (existing behavior, but cached)
        try:
            return self._translate_plain_text_unit(
                source_text, target_language, glossary_directory
            )
        except (ValueError, ConnectionError) as llm_error:
            logger.warning("LLM translation failed: %s", llm_error)
            return source_text

    def translate_document(
        self,
        input_file_path: Path,
        output_file_path: Path,
        source_language: str,  # noqa: ARG002
        target_language: str,
        glossary_directory: str | None = None,
    ) -> None:
        """
        Translate document by reading and translating content.

        Handles SRT files using subtitle translation and other files as text.

        Args:
            input_file_path: Path to input file
            output_file_path: Path to output file
            source_language: Source language code (not used)
            target_language: Target language code
            glossary_directory: Path to glossary directory (optional)
        """
        # For SRT files, use subtitle translation
        if input_file_path.suffix == ".srt":
            srt_content = input_file_path.read_text(encoding="utf-8")
            subtitle_list = list(srt.parse(srt_content))
            logger.info(
                "Translating SRT file %s with %d subtitles...",
                input_file_path,
                len(subtitle_list),
            )
            translated_subtitle_list = self.translate_srt_with_validation(
                subtitle_list,
                target_language,
                glossary_directory,
                input_file_path=input_file_path,
            )

            translated_srt_content = srt.compose(
                translated_subtitle_list, reindex=False
            )
            logger.info(
                "Completed translating SRT file %s with %d subtitles...",
                input_file_path,
                len(subtitle_list),
            )
            output_file_path.write_text(translated_srt_content, encoding="utf-8")
        else:
            # For other files, treat as text
            file_content = input_file_path.read_text(encoding="utf-8")
            translated_file_content = self.translate_text(
                file_content, target_language, glossary_directory=glossary_directory
            )
            output_file_path.write_text(translated_file_content, encoding="utf-8")

    def _get_translation_validation_system_prompt(
        self,
        source_language: str,
        target_language: str,
    ) -> str:
        target_language_display_name = (
            settings.COURSE_TRANSLATIONS_SUPPORTED_LANGUAGES.get(
                target_language, target_language
            )
        )
        source_language_display_name = (
            settings.COURSE_TRANSLATIONS_SUPPORTED_LANGUAGES.get(
                source_language, source_language
            )
        )

        return (
            "You are a professional language editor.\n\n"
            "Review the following translated XML/HTML document and correct ONLY linguistic issues in the target language.\n\n"
            "ALLOWED CHANGES (ONLY THESE):\n"
            "- Grammar and article agreement\n"
            "- Spelling and punctuation\n"
            "- Obvious encoding artifacts (e.g., broken characters, malformed symbols)\n"
            "- Consistency in verb mood and tense where directly implied by the source text\n\n"
            "ABSOLUTE RULES (NON-NEGOTIABLE):\n"
            "- DO NOT change, add, remove, or reorder any XML/HTML tags\n"
            "- DO NOT change indentation, line breaks, or spacing\n"
            "- DO NOT paraphrase, rewrite, summarize, or expand content\n"
            "- DO NOT translate anything new\n"
            "- DO NOT change meaning, tone, or register\n"
            "- Only edit visible text nodes and approved user-facing attribute VALUES\n"
            "- DO NOT change the options or correct attributes of <optioninput>\n"
            "- Attribute NAMES must never be changed\n\n"
            f"SOURCE LANGUAGE: {source_language_display_name} ({source_language})\n"
            f"TARGET LANGUAGE: {target_language_display_name} ({target_language})\n\n"
            "OUTPUT FORMAT (exactly):\n"
            f"{TRANSLATION_MARKER_START}\n"
            "<Corrected XML/HTML content>\n"
            f"{TRANSLATION_MARKER_END}\n\n"
            "Output NOTHING else."
        )

    def validate_translation(
        self,
        *,
        source_language: str,
        target_language: str,
        source_content: str,
        translated_content: str,
        **call_kwargs: Any,
    ) -> str:
        """
        Validate and fix a translated XML/HTML document by sending the full markup blob
        to the LLM. This bypasses the DOM-aware translate_text() flow intentionally.

        ``call_kwargs`` reaches the provider call unchanged, so a caller that
        wants a different timeout or no client retries can say so without
        changing what translate_course does.
        """
        if not translated_content or not translated_content.strip():
            return translated_content

        system_prompt = self._get_translation_validation_system_prompt(
            source_language=source_language,
            target_language=target_language,
        )

        user_payload = (
            "SOURCE DOCUMENT (reference only):\n"
            f"{source_content}\n\n"
            "TRANSLATED DOCUMENT (correct this; preserve tags/spacing exactly):\n"
            f"{translated_content}\n"
        )

        call_kwargs.setdefault("timeout", VALIDATION_TIMEOUT)
        llm_response = self._call_llm(system_prompt, user_payload, **call_kwargs)
        return self._parse_text_response(llm_response)

    def _get_rating_system_prompt(
        self, source_language: str, target_language: str
    ) -> str:
        target_display = settings.COURSE_TRANSLATIONS_SUPPORTED_LANGUAGES.get(
            target_language, target_language
        )
        source_display = settings.COURSE_TRANSLATIONS_SUPPORTED_LANGUAGES.get(
            source_language, source_language
        )
        example = (
            '{"accuracy": 8, "fluency": 7, "terminology": 9, '
            '"justification": "one short sentence"}'
        )
        return (
            "You are an impartial expert translation evaluator.\n\n"
            f"You are given a SOURCE document in {source_display} "
            f"({source_language}) and one candidate translation of it into "
            f"{target_display} ({target_language}).\n\n"
            "Score the translation on each criterion as an integer from "
            f"{MIN_RATING} to {MAX_RATING}:\n"
            "- accuracy: meaning preserved; nothing added, dropped or mistranslated\n"
            "- fluency: grammar, register and phrasing natural to a native reader\n"
            "- terminology: technical terms, proper nouns, brand names and acronyms "
            "handled correctly and consistently\n\n"
            "Use the whole scale:\n"
            "10 = publication ready; a native subject expert would ship it unchanged\n"
            " 8 = one or two minor wording choices a reviewer might change; no errors\n"
            " 6 = understandable and correct, but reads as translated\n"
            " 4 = a real error: a mistranslated term, dropped nuance, or wrong register\n"
            " 2 = multiple errors, or passages a learner would misread\n"
            " 1 = unusable\n\n"
            "Ignore markup entirely: tags, attribute names, indentation and "
            "whitespace are not part of the translation being judged.\n\n"
            "OUTPUT FORMAT (exactly):\n"
            f"{TRANSLATION_MARKER_START}\n"
            f"{example}\n"
            f"{TRANSLATION_MARKER_END}\n\n"
            "RULES:\n"
            "1. Output ONLY the JSON object between the markers. "
            "No prose, no code fences.\n"
            "2. All four fields are required. The three scores are integers from "
            f"{MIN_RATING} to {MAX_RATING}.\n"
            "3. justification is ONE English sentence, under "
            f"{MAX_JUSTIFICATION_CHARS} characters."
        )

    def rate_translation(
        self,
        *,
        source_language: str,
        target_language: str,
        source_content: str,
        translated_content: str,
    ) -> Rating:
        """
        Score one candidate translation on its own, seeing no other candidate.

        A reply that cannot be trusted raises ``ValueError``, exactly as an API
        failure raises its own error: the caller drops the judge either way, so
        one failure channel is enough.
        """
        system_prompt = self._get_rating_system_prompt(source_language, target_language)
        user_payload = (
            f"SOURCE DOCUMENT ({source_language}):\n{source_content}\n\n"
            f"CANDIDATE TRANSLATION ({target_language}):\n{translated_content}\n"
        )
        return parse_rating_response(
            self._call_llm(
                system_prompt,
                user_payload,
                timeout=SCORING_TIMEOUT,
                max_retries=NO_CLIENT_RETRIES,
            )
        )

    def _get_ranking_system_prompt(
        self, source_language: str, target_language: str, labels: list[str]
    ) -> str:
        target_display = settings.COURSE_TRANSLATIONS_SUPPORTED_LANGUAGES.get(
            target_language, target_language
        )
        source_display = settings.COURSE_TRANSLATIONS_SUPPORTED_LANGUAGES.get(
            source_language, source_language
        )
        label_list = ", ".join(labels)
        example = (
            '{"ranks": {'
            + ", ".join(
                f'"{label}": {position}'
                for position, label in enumerate(labels, start=1)
            )
            + "}}"
        )
        return (
            "You are an impartial expert translation evaluator.\n\n"
            f"You are given a SOURCE document in {source_display} "
            f"({source_language}) and {len(labels)} candidate translations of it "
            f"into {target_display} ({target_language}), labelled {label_list}. "
            "The labels are anonymous and say nothing about which system produced "
            "a translation. Judge only the text in front of you.\n\n"
            "Rank the candidates against each other: rank 1 is the best overall "
            f"translation, rank {len(labels)} the worst.\n\n"
            "Prefer the translation a native subject expert would ship with the "
            "fewest changes. Ignore markup entirely — tags, attribute names, "
            "indentation and whitespace are identical across candidates and are "
            "not part of what is being judged.\n\n"
            "OUTPUT FORMAT (exactly):\n"
            f"{TRANSLATION_MARKER_START}\n"
            f"{example}\n"
            f"{TRANSLATION_MARKER_END}\n\n"
            "RULES:\n"
            "1. Output ONLY the JSON object between the markers. "
            "No prose, no code fences.\n"
            f"2. Include exactly one entry per label you were given: {label_list}.\n"
            f"3. Ranks are whole numbers from 1 to {len(labels)}. Give two "
            "candidates the same rank only if they are genuinely "
            "indistinguishable."
        )

    def rank_translations(
        self,
        *,
        source_language: str,
        target_language: str,
        source_content: str,
        candidates: dict[str, str],
    ) -> dict[str, int]:
        """
        Rank several candidate translations seen side by side, in one call.

        ``candidates`` maps an anonymized label to that candidate's translation.
        Returns ``{label: position}``; a reply that cannot be trusted raises
        ``ValueError``.
        """
        labels = list(candidates)
        system_prompt = self._get_ranking_system_prompt(
            source_language, target_language, labels
        )
        payload = [f"SOURCE DOCUMENT ({source_language}):\n{source_content}"]
        payload += [
            f"CANDIDATE {label} ({target_language}):\n{text}"
            for label, text in candidates.items()
        ]
        raw_response = self._call_llm(
            system_prompt,
            "\n\n".join(payload),
            timeout=RANKING_TIMEOUT,
            max_retries=NO_CLIENT_RETRIES,
        )
        return parse_ranking_response(raw_response, labels)

    def translate_grading_types(
        self,
        terms: list[str],
        target_language: str,
        glossary_directory: str | None = None,
    ) -> dict[str, str]:
        """
        Translate all grading type strings in a single LLM call, enforcing uniqueness.

        Sends all terms together so the LLM can see the full set and choose
        translations that are clearly distinct from one another — even for
        semantically similar English terms like "Homework" and "Assignment".

        Args:
            terms: Grading type strings to translate.  Duplicates are deduplicated
                before sending to the LLM; every input term is present in the
                returned mapping.
            target_language: Target language code
            glossary_directory: Optional path to glossary directory

        Returns:
            Mapping of original term → translated term for every input term.

        Raises:
            ValueError: If the LLM returns the same translation for two different
                input terms, as duplicate translations would break course grading.
        """
        from ol_openedx_course_translations.utils.course_translations import (  # noqa: PLC0415
            load_glossary,
        )

        if not terms:
            return {}

        # Deduplicate while preserving order so the LLM sees a minimal set.
        unique_terms = list(dict.fromkeys(terms))
        target_language_display_name = (
            settings.COURSE_TRANSLATIONS_SUPPORTED_LANGUAGES.get(
                target_language, target_language
            )
        )
        system_prompt = (
            f"You are a professional academic translator. "
            f"Translate the following English course grading category names to "
            f"{target_language_display_name} ({target_language}).\n\n"
            "CRITICAL REQUIREMENTS:\n"
            "1. Each grading category MUST receive a UNIQUE translation that is clearly "
            "distinct from all others.\n"
            "2. Even if two English terms are semantically similar "
            "(e.g., 'Homework' vs 'Assignment'), their translations MUST be "
            "DIFFERENT words or phrases so that instructors and students can "
            "unambiguously tell the categories apart.\n"
            "3. Choose the most natural and precise academic translation for each term.\n"
            "4. Short abbreviations (e.g., 'HW', 'Ex') should be translated to their "
            "target-language equivalents or kept as recognizable abbreviations.\n\n"
            "INPUT FORMAT:\n"
            ":::ID:::\n"
            "English term\n\n"
            "OUTPUT FORMAT (exactly):\n"
            ":::ID:::\n"
            "Translated term\n\n"
            "RULES:\n"
            "1. Preserve ALL :::ID::: markers exactly.\n"
            "2. Do not add extra IDs or merge IDs.\n"
            "3. Output only the translations (no explanations).\n"
            "4. ALL translations MUST be distinct — no two IDs may share the same output.\n"
        )

        if glossary_directory:
            glossary_terms = load_glossary(target_language, glossary_directory)
            if glossary_terms:
                system_prompt += (
                    f"\nGLOSSARY TERMS (use these translations):\n{glossary_terms}\n"
                )

        payload_parts: list[str] = []
        for term_index, term in enumerate(unique_terms):
            payload_parts.append(f":::{term_index}:::")
            payload_parts.append(term)
            payload_parts.append("")
        user_payload = "\n".join(payload_parts)

        llm_response = self._call_llm(system_prompt, user_payload)
        id_pattern = re.compile(r":::(\d+):::\s*(.*?)(?=:::\d+:::|$)", re.DOTALL)
        matches = id_pattern.findall(llm_response)
        parsed_translations: dict[int, str] = {
            int(match_id): match_text.strip() for match_id, match_text in matches
        }

        # Build unique-term mapping, falling back to original if an ID was skipped.
        unique_result: dict[str, str] = {}
        for term_index, term in enumerate(unique_terms):
            unique_result[term] = parsed_translations.get(term_index, term)

        # Validate uniqueness: no two DISTINCT source terms may share a translation.
        seen_translations: dict[str, str] = {}
        duplicates: list[str] = []
        for original, translated in unique_result.items():
            if translated in seen_translations:
                duplicates.append(
                    f"'{original}' and '{seen_translations[translated]}' "
                    f"both translate to '{translated}'"
                )
            else:
                seen_translations[translated] = original

        if duplicates:
            duplicate_details = "; ".join(duplicates)
            msg = (
                f"LLM returned duplicate translations for grading types: "
                f"{duplicate_details}. "
                "Duplicate translations would break course grading. "
                "Please retry or use a different model."
            )
            raise ValueError(msg)

        # Expand back to all input terms (including any that were deduplicated).
        return {term: unique_result[term] for term in terms}


class OpenAIProvider(LLMProvider):
    """OpenAI translation provider."""

    litellm_prefix = "openai"

    def __init__(  # noqa: PLR0913, PLR0917
        self,
        primary_api_key: str,
        model_name: str | None = None,
        srt_batch_size: int = 50,
        litellm_timeout: int = settings.LITE_LLM_REQUEST_TIMEOUT,
        max_chunk_retries: int = MAX_CHUNK_RETRIES,
        temperature: float = TRANSLATION_TEMPERATURE,
    ):
        """
        Initialize OpenAI provider.

        Args:
            primary_api_key: OpenAI API key
            model_name: OpenAI model name (e.g., "gpt-5.2")

        Raises:
            ValueError: If model_name is not provided
        """
        if not model_name:
            msg = f"model_name is required for {type(self).__name__}"
            raise ValueError(msg)
        super().__init__(
            primary_api_key,
            f"{self.litellm_prefix}/{model_name}",
            srt_batch_size=srt_batch_size,
            litellm_timeout=litellm_timeout,
            max_chunk_retries=max_chunk_retries,
            temperature=temperature,
        )


class AzureOpenAIProvider(OpenAIProvider):
    """
    Azure OpenAI translation provider, authenticated with an Entra ID token.

    Key auth is disabled on the Azure OpenAI accounts, so there is no API key.
    ``model_name`` is the Azure deployment name, which litellm expects as
    ``azure/<deployment>``. Prompts are inherited from OpenAIProvider because
    the deployments serve OpenAI models.
    """

    litellm_prefix = "azure"

    def __init__(  # noqa: PLR0913, PLR0917
        self,
        api_base: str,
        api_version: str,
        model_name: str | None = None,
        srt_batch_size: int = 50,
        litellm_timeout: int = settings.LITE_LLM_REQUEST_TIMEOUT,
        max_chunk_retries: int = MAX_CHUNK_RETRIES,
        temperature: float = TRANSLATION_TEMPERATURE,
    ):
        """
        Initialize Azure OpenAI provider.

        Args:
            api_base: Azure OpenAI account endpoint
            api_version: Azure OpenAI REST API version
            model_name: Azure deployment name (e.g., "gpt-5.2")

        Raises:
            ValueError: If model_name is not provided
        """
        super().__init__(
            "",
            model_name,
            srt_batch_size=srt_batch_size,
            litellm_timeout=litellm_timeout,
            max_chunk_retries=max_chunk_retries,
            temperature=temperature,
        )
        self.api_base = api_base
        self.api_version = api_version

    def _completion_auth_kwargs(self) -> dict[str, Any]:
        return {
            "api_base": self.api_base,
            "api_version": self.api_version,
            "azure_ad_token_provider": get_azure_token_provider(),
        }


class GeminiProvider(LLMProvider):
    """Gemini translation provider."""

    def __init__(  # noqa: PLR0913, PLR0917
        self,
        primary_api_key: str,
        model_name: str | None = None,
        srt_batch_size: int = 50,
        litellm_timeout: int = settings.LITE_LLM_REQUEST_TIMEOUT,
        max_chunk_retries: int = MAX_CHUNK_RETRIES,
        temperature: float = GEMINI_TEMPERATURE,
    ):
        """
        Initialize Gemini provider.

        Args:
            primary_api_key: Gemini API key
            model_name: Gemini model name (e.g., "gemini-3.1-pro-preview")

        Raises:
            ValueError: If model_name is not provided
        """
        if not model_name:
            msg = "model_name is required for GeminiProvider"
            raise ValueError(msg)
        super().__init__(
            primary_api_key,
            f"gemini/{model_name}",
            srt_batch_size=srt_batch_size,
            litellm_timeout=litellm_timeout,
            max_chunk_retries=max_chunk_retries,
            temperature=temperature,
        )


class MistralProvider(LLMProvider):
    """Mistral translation provider."""

    def __init__(  # noqa: PLR0913, PLR0917
        self,
        primary_api_key: str,
        model_name: str | None = None,
        srt_batch_size: int = 20,
        litellm_timeout: int = 600,
        max_chunk_retries: int = 2,
        temperature: float = TRANSLATION_TEMPERATURE,
    ):
        """
        Initialize Mistral provider.

        Args:
            primary_api_key: Mistral API key
            model_name: Mistral model name (e.g., "mistral-large-latest")

        Raises:
            ValueError: If model_name is not provided
        """
        if not model_name:
            msg = "model_name is required for MistralProvider"
            raise ValueError(msg)
        super().__init__(
            primary_api_key,
            f"mistral/{model_name}",
            srt_batch_size=srt_batch_size,
            litellm_timeout=litellm_timeout,
            max_chunk_retries=max_chunk_retries,
            temperature=temperature,
        )

    def _extra_subtitle_rules(self) -> str:
        """
        Keep Mistral's ID count 1:1 when it merges fragments.

        It was observed dropping IDs when it merged; the rule concedes the
        merge and asks for a blank target in place of the absorbed fragment.
        Downstream a blank cue and an omitted one both end up as empty
        content — ``_parse_structured_response`` writes ``content=""``
        either way, and ``detect_blank_cues`` only reports runs of two or
        more — so whether the rule is working cannot be read off the output.
        Only the parser's warning for a missing target tells them apart, and
        that is a log line, not data.
        """
        return (
            "9. Even if you merge fragmented sentences in translation, maintain "
            "1:1 ID mapping by adding blank translation for the merged "
            "fragment.\n"
        )


class AnthropicProvider(LLMProvider):
    """Anthropic translation provider."""

    def __init__(  # noqa: PLR0913, PLR0917
        self,
        primary_api_key: str,
        model_name: str | None = None,
        srt_batch_size: int = 50,
        litellm_timeout: int = settings.LITE_LLM_REQUEST_TIMEOUT,
        max_chunk_retries: int = MAX_CHUNK_RETRIES,
        temperature: float = TRANSLATION_TEMPERATURE,
    ):
        """
        Initialize Anthropic provider.

        Args:
            primary_api_key: Anthropic API key
            model_name: Anthropic model name (e.g., "claude-opus-5")

        Raises:
            ValueError: If model_name is not provided
        """
        if not model_name:
            msg = "model_name is required for AnthropicProvider"
            raise ValueError(msg)
        super().__init__(
            primary_api_key,
            f"anthropic/{model_name}",
            srt_batch_size=srt_batch_size,
            litellm_timeout=litellm_timeout,
            max_chunk_retries=max_chunk_retries,
            temperature=temperature,
        )
