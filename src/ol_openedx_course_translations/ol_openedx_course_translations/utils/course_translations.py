"""Utility functions for course translations.

This module includes DOM-aware helpers for translating HTML/XML safely by:
- Extracting only text nodes and allowlisted attribute VALUES as independent units
- Sending only those units to translation providers (never raw markup blobs)
- Reinserting translations without changing markup structure, tag names,
or attribute names
"""

import json
import logging
import re
import shlex
import shutil
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from xml.etree.ElementTree import Element

import srt
from defusedxml import ElementTree
from django.conf import settings
from django.core.management.base import CommandError
from lxml import etree

from ol_openedx_course_translations.providers.llm_providers import (
    AnthropicProvider,
    AzureOpenAIProvider,
    GeminiProvider,
    LLMProvider,
    MistralProvider,
    OpenAIProvider,
)
from ol_openedx_course_translations.utils.constants import (
    ANSWER_PLACEHOLDER,
    PROVIDER_ANTHROPIC,
    PROVIDER_AZURE,
    PROVIDER_GEMINI,
    PROVIDER_MISTRAL,
    PROVIDER_OPENAI,
    TRANSLATABLE_ATTRS_BASE,
    XML_FORMAT_ATTR,
)

logger = logging.getLogger(__name__)

# Adding a provider is one row here, not a branch in get_translation_provider.
PROVIDER_CLASSES: dict[str, type[LLMProvider]] = {
    PROVIDER_ANTHROPIC: AnthropicProvider,
    PROVIDER_GEMINI: GeminiProvider,
    PROVIDER_MISTRAL: MistralProvider,
    PROVIDER_OPENAI: OpenAIProvider,
}


def looks_like_markup(value: str) -> bool:
    """
    Heuristic to determine if a string looks like markup (XML/HTML).
    """
    if not value:
        return False
    # Require at least one tag-like token; avoid accepting plain prose
    return bool(re.search(r"</?[\w:-]+(?:\s|>|/)", value))


def parse_and_validate_provider_spec(provider_spec: str) -> tuple[str, str | None]:
    """
    Parse and validate provider specification into provider name and model.

    Resolves model from settings if not provided in specification.

    Args:
        provider_spec: Provider specification

    Returns:
        Tuple of (provider_name, model_name), resolved from settings if not
        specified.

    Raises:
        CommandError: If provider specification format is invalid
        or model and api_key cannot be resolved
    """
    # Parse the specification
    if "/" in provider_spec:
        parts = provider_spec.split("/", 1)
        if len(parts) != 2 or not parts[0] or not parts[1]:  # noqa: PLR2004
            error_msg = (
                f"Invalid provider specification: {provider_spec}. "
                "Use format 'PROVIDER' or 'PROVIDER/MODEL' "
                "(e.g., 'openai', 'openai/gpt-5.2')"
            )
            raise CommandError(error_msg)
        provider_name = parts[0].lower()
        model_name = parts[1]
    else:
        provider_name = provider_spec.lower()
        model_name = None

    # Try to get default model from settings
    providers_config = getattr(settings, "TRANSLATIONS_PROVIDERS", {})
    if provider_name not in providers_config:
        error_msg = (
            f"Provider '{provider_name}' not configured in TRANSLATIONS_PROVIDERS. "
            f"Available providers: {', '.join(providers_config.keys())}"
        )
        raise CommandError(error_msg)

    provider_config = providers_config[provider_name]
    api_key = provider_config.get("api_key")
    if provider_name != PROVIDER_AZURE and not api_key:
        error_msg = (
            f"API key for provider '{provider_name}' is not configured in "
            "TRANSLATIONS_PROVIDERS. Please set the 'api_key' in settings."
        )
        raise CommandError(error_msg)

    # If model is explicitly provided, return it
    if model_name:
        return provider_name, model_name

    default_model = provider_config.get("default_model")
    if not default_model:
        error_msg = (
            f"No model specified for provider '{provider_name}' and no "
            f"default_model found in TRANSLATIONS_PROVIDERS['{provider_name}']. "
            f"Either specify a model (e.g., '{provider_name}/gpt-5.2') or "
            f"configure a default_model in settings."
        )
        raise CommandError(error_msg)

    return provider_name, default_model


def get_translation_provider(
    provider_name: str,
    model_name: str | None = None,
):
    """
    Get translation provider instance based on provider name.

    Note: This function assumes validation has already been done via
    _parse_and_validate_provider_spec() in the management command.

    Args:
        provider_name: Name of the provider (anthropic, openai, azure, gemini,
            mistral)
        model_name: Model name to use

    Returns:
        Translation provider instance

    Raises:
        ValueError: If provider configuration is invalid
    """
    # Handle LLM providers
    providers_config = getattr(settings, "TRANSLATIONS_PROVIDERS", {})
    provider_config = providers_config[provider_name]

    # Azure authenticates with an Entra ID token, so its entry has no api_key.
    if provider_name == PROVIDER_AZURE:
        return AzureOpenAIProvider(
            provider_config["api_base"], provider_config["api_version"], model_name
        )

    api_key = provider_config["api_key"]

    try:
        provider_class = PROVIDER_CLASSES[provider_name]
    except KeyError:
        msg = f"Unknown provider: {provider_name}"
        raise ValueError(msg) from None
    return provider_class(api_key, model_name)


def translate_grading_policy(  # noqa: C901
    policy_file_path: Path,
    target_language: str,
    provider,
    content_glossary: str | None = None,
) -> dict[str, str]:
    """
    Translate grading_policy.json synchronously and return a grading type mapping.

    Translates ``short_label`` and ``type`` fields in the GRADER section and
    writes the result back to the file.  Returns a mapping of original ``type``
    values to their translated equivalents so callers can apply consistent
    translations to the ``format`` attribute in XML content files.

    For LLM providers, all values are sent in a **single** LLM call with a
    custom prompt that instructs the model to produce distinct translations for
    every term.  If the LLM still produces duplicate translations for different
    grading types, a ``ValueError`` is raised so the calling command can abort
    with a clear error — duplicate grading-type translations would corrupt
    course grading.

    Args:
        policy_file_path: Path to the grading_policy.json file
        target_language: Target language code
        provider: Translation provider instance
        content_glossary: Optional glossary directory path

    Returns:
        Mapping of original type values to translated type values.
        Empty dict if no types were translated.

    Raises:
        ValueError: If the LLM returns duplicate
            translations for different grading type strings.
    """
    grading_policy_data = json.loads(policy_file_path.read_text(encoding="utf-8"))
    grader_items = grading_policy_data.get("GRADER", [])

    if not grader_items:
        return {}

    keys_to_translate = ["short_label", "type"]
    type_mapping: dict[str, str] = {}
    policy_updated = False

    # Collect every value that needs translating across all GRADER entries.
    # Duplicates are fine — translate_grading_types deduplicates internally.
    all_terms: list[str] = []
    for grader_item in grader_items:
        for key in keys_to_translate:
            value = grader_item.get(key)
            if value:
                all_terms.append(value)

    # Single LLM call — raises ValueError on duplicate translations.
    terms_mapping = provider.translate_grading_types(
        all_terms, target_language, content_glossary
    )

    for grader_item in grader_items:
        for key in keys_to_translate:
            if key in grader_item:
                original_value = grader_item[key]
                translated_value = terms_mapping.get(original_value)
                if translated_value is None:
                    translated_value = original_value
                if key == "type":
                    type_mapping[original_value] = translated_value
                grader_item[key] = translated_value
                policy_updated = True

    if policy_updated:
        policy_file_path.write_text(
            json.dumps(grading_policy_data, ensure_ascii=False, indent=4),
            encoding="utf-8",
        )

    return type_mapping


def apply_format_attribute_mapping(
    xml_content: str,
    original_format: str,
    grading_type_mapping: dict[str, str],
) -> str:
    """
    Replace the ``format`` attribute in XML content using the grading type mapping.

    Looks up *original_format* (the pre-translation value) in *grading_type_mapping*
    and, if found, overwrites whatever the translation provider wrote for the
    ``format`` attribute with the consistent pre-translated value.  This prevents
    the translation provider from producing a different translation of the same grading
    type string in the policy file vs. individual XML content files.

    Args:
        xml_content: XML content as string
        original_format: Original ``format`` attribute value (before translation)
        grading_type_mapping: Mapping of original type -> translated type

    Returns:
        Updated XML content with consistent ``format`` attribute, or original
        content if the mapping does not contain a match.
    """
    mapped_format = grading_type_mapping.get(original_format)
    if not mapped_format:
        return xml_content

    try:
        xml_root = ElementTree.fromstring(xml_content)
        if XML_FORMAT_ATTR in xml_root.attrib:
            xml_root.set(XML_FORMAT_ATTR, mapped_format)
            return ElementTree.tostring(xml_root, encoding="unicode")
    except ElementTree.ParseError as e:
        logger.warning(
            "Failed to apply format mapping to XML content "
            "(original_format=%r, mapped_format=%r): %s",
            original_format,
            mapped_format,
            e,
        )

    return xml_content


def update_video_xml_transcripts(xml_content: str, target_language: str) -> str:
    """
    Update video XML transcripts for target language.

    Args:
        xml_content: XML content as string
        target_language: Target language code

    Returns:
        Updated XML content with target language transcripts
    """
    try:
        xml_root = ElementTree.fromstring(xml_content)
        # Update transcripts attribute in <video> tag
        if xml_root.tag == "video" and "transcripts" in xml_root.attrib:
            transcripts_json_str = xml_root.attrib["transcripts"].replace("&quot;", '"')
            transcripts_dict = json.loads(transcripts_json_str)

            for key in list(transcripts_dict.keys()):
                value = transcripts_dict[key]
                new_value = re.sub(
                    r"-[a-zA-Z]{2}\.srt$",
                    f"-{target_language}.srt",
                    value,
                )
                transcripts_dict[target_language] = new_value

            xml_root.set(
                "transcripts", json.dumps(transcripts_dict, ensure_ascii=False)
            )

        return ElementTree.tostring(xml_root, encoding="unicode")
    except (ElementTree.ParseError, json.JSONDecodeError) as e:
        logger.warning("Failed to update video XML transcripts: %s", e)
        return xml_content


def update_course_language_attribute(course_dir: Path, target_language: str) -> None:
    """
    Update language attribute in course XML files.

    Args:
        course_dir: Parent course directory path
        target_language: Target language code
    """
    for xml_file in (course_dir / "course").glob("*.xml"):
        try:
            xml_content = xml_file.read_text(encoding="utf-8")
            xml_root = ElementTree.fromstring(xml_content)

            # Check if root tag is 'course' and has language attribute
            if xml_root.tag == "course" and "language" in xml_root.attrib:
                current_language = xml_root.attrib["language"]
                xml_root.set("language", target_language)
                updated_xml_content = ElementTree.tostring(xml_root, encoding="unicode")
                xml_file.write_text(updated_xml_content, encoding="utf-8")
                logger.debug(
                    "Updated language attribute in %s from %s to %s",
                    xml_file,
                    current_language,
                    target_language,
                )
        except (OSError, ElementTree.ParseError) as e:
            logger.warning("Failed to update language attribute in %s: %s", xml_file, e)


def translate_policy_fields(  # noqa: C901
    course_policy_obj: dict,
    target_language: str,
    provider,
    glossary_directory: str | None = None,
) -> None:
    """
    Translate fields in policy object.

    Args:
        course_policy_obj: Policy object dictionary
        target_language: Target language code
        provider: Translation provider instance
        glossary_directory: Optional glossary directory path
    """
    # Translate string fields
    string_fields = ["advertised_start", "display_name", "display_organization"]
    for field in string_fields:
        if field in course_policy_obj:
            translated = provider.translate_text(
                course_policy_obj[field],
                target_language,
                glossary_directory=glossary_directory,
            )
            course_policy_obj[field] = translated

    # Update language attribute
    course_policy_obj["language"] = target_language

    # Translate discussion topics
    if "discussion_topics" in course_policy_obj:
        topics = course_policy_obj["discussion_topics"]
        if isinstance(topics, dict):
            translated_topics = {}
            for key, value in topics.items():
                translated_key = provider.translate_text(
                    key, target_language, glossary_directory=glossary_directory
                )
                translated_topics[translated_key] = value
            course_policy_obj["discussion_topics"] = translated_topics

    # Translate learning info
    if "learning_info" in course_policy_obj and isinstance(
        course_policy_obj["learning_info"], list
    ):
        translated_info = [
            provider.translate_text(
                item, target_language, glossary_directory=glossary_directory
            )
            for item in course_policy_obj["learning_info"]
        ]
        course_policy_obj["learning_info"] = translated_info

    # Translate tabs
    if "tabs" in course_policy_obj and isinstance(course_policy_obj["tabs"], list):
        for tab in course_policy_obj["tabs"]:
            if isinstance(tab, dict) and "name" in tab:
                tab["name"] = provider.translate_text(
                    tab["name"],
                    target_language,
                    glossary_directory=glossary_directory,
                )

    # Translate XML attributes
    if "xml_attributes" in course_policy_obj and isinstance(
        course_policy_obj["xml_attributes"], dict
    ):
        xml_attributes_dict = course_policy_obj["xml_attributes"]
        translatable_xml_fields = ["display_name", "info_sidebar_name"]
        for xml_field_name in translatable_xml_fields:
            if xml_field_name in xml_attributes_dict:
                translated_value = provider.translate_text(
                    xml_attributes_dict[xml_field_name],
                    target_language,
                    glossary_directory=glossary_directory,
                )
                xml_attributes_dict[xml_field_name] = translated_value


def get_srt_output_filename(input_filename: str, target_language: str) -> str:
    """
    Generate output filename for translated SRT file.

    Args:
        input_filename: Original SRT filename
        target_language: Target language code

    Returns:
        Output filename with target language code
    """
    target_language = LanguageCode(target_language).to_bcp47()
    if "-" in input_filename and input_filename.endswith(".srt"):
        filename_parts = input_filename.rsplit("-", 1)
        return f"{filename_parts[0]}-{target_language}.srt"
    return input_filename


def create_translated_copy(source_course_dir: Path, target_language: str) -> Path:
    """
    Create a copy of the course for translation.

    Args:
        source_course_dir: Path to source course directory
        target_language: Target language code

    Returns:
        Path to translated course directory

    Raises:
        CommandError: If translation directory already exists
    """
    source_base_name = source_course_dir.name
    translated_dir_name = f"{target_language}_{source_base_name}"
    translated_course_dir = source_course_dir.parent / translated_dir_name

    if translated_course_dir.exists():
        error_msg = f"Translation directory already exists: {translated_course_dir}"
        raise CommandError(error_msg)

    shutil.copytree(source_course_dir, translated_course_dir)
    logger.info("Created translation copy: %s", translated_course_dir)
    return translated_course_dir


def update_video_xml_complete(xml_content: str, target_language: str) -> str:  # noqa: C901
    """
    Update video XML transcripts and transcript tags for the target language.
    This is a more complete version that handles nested transcript elements.

    Args:
        xml_content: XML content as string
        target_language: Target language code

    Returns:
        Updated XML content with all video transcript references
    """
    try:
        xml_root = ElementTree.fromstring(xml_content)
        target_language = LanguageCode(target_language).to_bcp47()
        # Update transcripts attribute in <video>
        if xml_root.tag == "video" and "transcripts" in xml_root.attrib:
            transcripts_json_str = xml_root.attrib["transcripts"].replace("&quot;", '"')
            transcripts_dict = json.loads(transcripts_json_str)
            for transcript_key in list(transcripts_dict.keys()):
                transcript_value = transcripts_dict[transcript_key]
                new_transcript_key = target_language
                new_transcript_value = re.sub(
                    r"-[a-zA-Z]{2}\.srt$",
                    f"-{new_transcript_key}.srt",
                    transcript_value,
                )
                transcripts_dict[new_transcript_key] = new_transcript_value
            updated_transcripts_json = json.dumps(transcripts_dict, ensure_ascii=False)
            xml_root.set("transcripts", updated_transcripts_json)

        # Add a new <transcript> tag inside <transcripts> for the target language
        for video_asset_element in xml_root.findall("video_asset"):
            for transcripts_element in video_asset_element.findall("transcripts"):
                existing_transcript_element = transcripts_element.find("transcript")
                new_transcript_element = Element("transcript")
                if existing_transcript_element is not None:
                    new_transcript_element.attrib = (
                        existing_transcript_element.attrib.copy()
                    )
                new_transcript_element.set("language_code", target_language)
                # Avoid duplicates
                if not any(
                    transcript_elem.attrib == new_transcript_element.attrib
                    for transcript_elem in transcripts_element.findall("transcript")
                ):
                    transcripts_element.append(new_transcript_element)

        # Add a new <transcript> tag for the target language
        for transcript_element in xml_root.findall("transcript"):
            transcript_src = transcript_element.get("src")
            if transcript_src:
                new_transcript_src = re.sub(
                    r"-[a-zA-Z]{2}\.srt$",
                    f"-{target_language}.srt",
                    transcript_src,
                )
                new_transcript_element = Element("transcript")
                new_transcript_element.set("language", target_language)
                new_transcript_element.set("src", new_transcript_src)
                # Avoid duplicates
                if not any(
                    existing_transcript.get("language") == target_language
                    and existing_transcript.get("src") == new_transcript_src
                    for existing_transcript in xml_root.findall("transcript")
                ):
                    xml_root.append(new_transcript_element)

        return ElementTree.tostring(xml_root, encoding="unicode")
    except (ElementTree.ParseError, json.JSONDecodeError, KeyError) as e:
        logger.warning("Failed to update video XML completely: %s", e)
        return xml_content


def get_translatable_file_paths(
    directory_path: Path,
    *,
    recursive: bool = False,
) -> list[Path]:
    """
    Get list of translatable file paths from a directory.

    Args:
        directory_path: Path to directory to scan
        recursive: Whether to search recursively

    Returns:
        List of translatable file paths
    """
    if recursive:
        translatable_file_paths: list[Path] = []
        for file_extension in settings.COURSE_TRANSLATIONS_TRANSLATABLE_EXTENSIONS:
            translatable_file_paths.extend(directory_path.rglob(f"*{file_extension}"))
    else:
        translatable_file_paths = [
            file_path
            for file_path in directory_path.iterdir()
            if file_path.is_file()
            and any(
                file_path.name.endswith(extension)
                for extension in settings.COURSE_TRANSLATIONS_TRANSLATABLE_EXTENSIONS
            )
        ]

    return translatable_file_paths


@dataclass(frozen=True)
class _TranslationUnitRef:
    """
    Reference to where a translation unit lives in the DOM.

    kind:
      - "text": element.text
      - "tail": element.tail
      - "attr": element.attrib[attr_name]
      - "option": one option of a dropdown's `options`, by its position

    protected: the expected answers swapped for placeholders in this unit, in
    placeholder order
    """

    kind: str
    xpath: str
    attr_name: str | None = None
    protected: tuple[str, ...] = ()
    option: int | None = None


class HtmlXmlTranslationHelper:
    """
    Extract/reinsert small translation units from HTML/XML without altering structure.

    Guarantees (best-effort; parser-dependent):
    - Never changes element/tag names or markup structure.
    - Never changes attribute names; only allowlisted attribute VALUES may be replaced.
    - Preserves whitespace/indentation by keeping leading/trailing whitespace untouched
      and translating only the "core" (stripped) text/attribute value.
    - Applies Open edX-specific rules:
      * Translate each option of an <optioninput>'s `options` on its own, then
        rebuild `options` and set `correct` from the same positions
      * Never translate `correct` on its own
      * Never adds `display_name` (only translates it if present)
      * Keeps a problem's expected answers (customresponse `expect`, non-regexp
        stringresponse `answer` and `additional_answer`) untranslated wherever its
        text quotes them, so "Type yes" never becomes "Tapez oui" while the
        grader still wants "yes"

    Limitations:
    - HTML parsing with lxml may normalize malformed HTML; prefer XML/XHTML
    where possible.
    - For HTML fragments, serialization attempts to return the <body> inner HTML.
    """

    # Tags whose text content should not be translated (non-user-visible).
    # answer holds a problem's Python grader, grader_payload its external
    # grader's config and additional_answer (in old OLX) an accepted answer, so
    # translating any of them can break grading.
    _SKIP_TEXT_TAGS = {
        "script",
        "style",
        "answer",
        "grader_payload",
        "additional_answer",
    }
    # Answers the platform compares a learner's input against. A regexp
    # stringresponse answer is a pattern, not text a learner types.
    # shortcut: an answer that only appears inside an <answer> grader's Python
    # (no expect attribute) isn't found; parse the grader if courses rely on it.
    _EXPECTED_ANSWERS_XPATH = (
        "//customresponse/@expect"
        # capa falls back to @answer when a customresponse has no @expect
        " | //customresponse[not(@expect)]/@answer"
        " | //stringresponse[not(contains(@type, 'regexp'))]/@answer"
        " | //stringresponse[not(contains(@type, 'regexp'))]/additional_answer/@answer"
        # Pre-2015 OLX puts it in the text; capa copies that to @answer on load
        " | //stringresponse[not(contains(@type, 'regexp'))]"
        "/additional_answer[not(@answer) or @answer='']/text()"
    )
    # Old OLX lists several answers in one, e.g. answer="yes_or_no"
    _ANSWER_SEPARATOR = "_or_"
    _MIN_PROTECTED_ANSWER_LENGTH = 2

    def __init__(self, *, is_xml: bool):
        self.is_xml = is_xml

    def parse(self, raw: str) -> etree._Element:
        # raw is always encoded to UTF-8 below, so both parsers are told so.
        # Otherwise HTML with no <meta charset> is read as Latin-1, and an
        # <?xml encoding=...?> or <meta charset> naming another charset wins:
        # either way "R²" comes back as "RÂ²".
        if self.is_xml:
            parser = etree.XMLParser(
                resolve_entities=False,
                no_network=True,
                recover=False,
                remove_blank_text=False,
                encoding="utf-8",
            )
            return etree.fromstring(raw.encode("utf-8"), parser=parser)
        # HTML: keep input formatting as much as possible; do not pretty-print later
        parser = etree.HTMLParser(
            no_network=True,
            remove_blank_text=False,
            encoding="utf-8",
        )
        return etree.fromstring(raw.encode("utf-8"), parser=parser)

    def parse_or_none(self, raw: str) -> etree._Element | None:
        """Parse markup, or None when it has no element at all."""
        try:
            return self.parse(raw)
        except AttributeError:
            # edx-platform's defuse_xml_libs() replaces lxml.etree, and its
            # fromstring raises here on an element-free document (a lone
            # comment, DOCTYPE or PI) where bare lxml returns None
            return None

    @staticmethod
    def _split_preserve_outer_ws(value: str) -> tuple[str, str, str]:
        """
        Split a string into (leading_ws, core, trailing_ws) such that:
        value == leading_ws + core + trailing_ws and core has no leading/trailing ws.

        This allows translating only `core` and re-wrapping it to preserve formatting.
        """
        if value is None:
            return "", "", ""
        m = re.match(r"^(\s*)(.*?)(\s*)$", value, flags=re.DOTALL)
        if not m:
            return "", value, ""
        return m.group(1), m.group(2), m.group(3)

    def _iter_elements(self, root: etree._Element) -> Iterable[etree._Element]:
        for el in root.iter():
            # Skip comments / processing instructions
            if not isinstance(el.tag, str):
                continue
            yield el

    @staticmethod
    def _is_translatable_attr(attr_name: str) -> bool:
        """
        Whether an attribute's value is translated: an allowlist, so data-*,
        aria-* (but aria-label), ids, links and a dropdown's options never are.
        """
        return attr_name in TRANSLATABLE_ATTRS_BASE

    def _should_translate_text_in_element(self, el: etree._Element) -> bool:
        return (el.tag or "").lower() not in self._SKIP_TEXT_TAGS

    @staticmethod
    def _looks_like_nontranslatable(value: str) -> bool:
        v = value.strip()
        if not v:
            return True
        # Avoid translating obvious identifiers/paths/urls
        if "://" in v or v.startswith(("/", "./")):
            return True
        if v.startswith("#") and len(v) > 1:
            return True
        # Avoid translating pure tokens/codes
        if re.fullmatch(r"[A-Za-z0-9_\-.:/]+", v) and not re.search(r"[A-Za-z]", v):  # noqa: SIM103
            return True
        return False

    def _expected_answer_pattern(self, root: etree._Element) -> re.Pattern | None:
        """
        Match the problem's expected answers as whole words, longest first so
        "York City" wins over "York". None when it has none. Answers shorter than
        two characters are left out, as they would match ordinary words like "a".
        """
        stripped = (
            answer.strip()
            for raw in root.xpath(self._EXPECTED_ANSWERS_XPATH)
            # capa splits only stringresponse answers on _or_, not expect
            for answer in (
                [raw]
                if raw.getparent().tag == "customresponse"
                else raw.split(self._ANSWER_SEPARATOR)
            )
        )
        answers = {
            answer
            for answer in stripped
            if len(answer) >= self._MIN_PROTECTED_ANSWER_LENGTH
        }
        if not answers:
            return None
        alternatives = "|".join(
            re.escape(answer) for answer in sorted(answers, key=len, reverse=True)
        )
        return re.compile(rf"(?<!\w)(?:{alternatives})(?!\w)", re.IGNORECASE)

    @staticmethod
    def _restore_answers(translated: str, protected: tuple[str, ...]) -> str | None:
        """Put the protected answers back, or None if the LLM dropped a placeholder."""
        for index, answer in enumerate(protected):
            placeholder = ANSWER_PLACEHOLDER.format(index)
            if placeholder not in translated:
                return None
            translated = translated.replace(placeholder, answer)
        return translated

    def locked_shape(self, raw: str) -> list:
        """
        Everything in the markup that translation must not change: where each
        element sits, its attribute names, the values of attributes that aren't
        translated (a dropdown's options and correct among them), the content of
        elements whose text isn't translated, and the exact expected answers each
        element's text quotes, plus any text after a comment. When an answer is
        also a common word in the target language ("no" in Spanish), a validator
        fix that drops one use of it is rejected too; the first translation is
        kept. Only meant to be compared with ==.
        """
        root = self.parse_or_none(raw)
        if root is None:
            return []
        answer_pattern = self._expected_answer_pattern(root)
        tree = root.getroottree()

        def quoted_answers(el: etree._Element) -> list:
            # Per slot, so an answer can't move from a label into the text
            slots = [
                ("text", el.text if self._should_translate_text_in_element(el) else ""),
                ("tail", el.tail),
                *sorted(
                    (n, v)
                    for n, v in el.attrib.items()
                    if self._is_translatable_attr(n)
                ),
            ]
            return [(slot, slot_shape(value or "")) for slot, value in slots]

        def slot_shape(value: str) -> str | list[str]:
            # Numbers, URLs and the like are never translated, so they must
            # come back as they were; elsewhere only the quoted answers matter
            if value.strip() and self._looks_like_nontranslatable(value.strip()):
                return value
            return answer_pattern.findall(value) if answer_pattern else []

        return [
            (
                # The path alone shows default-namespaced tags as *[n]
                (tree.getpath(el), el.tag),
                quoted_answers(el),
                # Its own text only: text after a comment inside it and its
                # child elements (a hint in <additional_answer>) are entries of
                # their own below
                None if self._should_translate_text_in_element(el) else el.text,
                # A dropdown's options and correct are not translatable
                # attributes, so they must come back exactly as they were
                sorted(
                    (name, None if self._is_translatable_attr(name) else value)
                    for name, value in el.attrib.items()
                ),
            )
            for el in self._iter_elements(root)
        ] + [
            # Text after a comment or processing instruction is never translated,
            # so it must come back exactly as it was
            (tree.getpath(node), node.tail)
            for node in root.iter()
            if not isinstance(node.tag, str) and node.tail
        ]

    @staticmethod
    def _is_dropdown(el: etree._Element) -> bool:
        """Whether el is a dropdown that lists its options in an attribute."""
        return (el.tag or "").lower() == "optioninput" and "options" in el.attrib

    @staticmethod
    def _parse_options(options: str) -> list[str] | None:
        """
        Parse a dropdown's options like capa's OptionInput.parse_options.

        Returns None for options capa would misread (not quoted strings) or that
        repeat, since then no single option can be the translated answer.
        """
        options = re.sub(r"([a-zA-Z])('|\\')([a-zA-Z])", r"\1&#39;\3", options)
        options = re.sub(r"\\'", r"&#39;", options)
        lexer = shlex.shlex(options[1:-1])
        lexer.quotes = "'"
        lexer.whitespace = ", "
        try:
            tokens = list(lexer)
        except ValueError:
            return None
        if not all(len(t) > 1 and t[0] == t[-1] == "'" for t in tokens):
            return None
        parsed = [token[1:-1].replace("&#39;", "'") for token in tokens]
        return parsed if len(set(parsed)) == len(parsed) else None

    def _dropdown_options(self, el: etree._Element) -> list[str] | None:
        """
        Return a dropdown's options, or None when they can't be translated one by one
        (not a dropdown, unreadable, repeated, or `correct` isn't one of them).
        """
        if not self._is_dropdown(el):
            return None
        options = self._parse_options(el.get("options", ""))
        return options if options and el.get("correct") in options else None

    def _set_dropdown_options(
        self, el: etree._Element, translated: dict[int, str]
    ) -> None:
        """
        Rebuild a dropdown's options from their translations and point `correct`
        at the same position.

        Each option is translated on its own and `correct` never is: the LLM
        writes a word in a list differently from the same word alone ("avril"
        vs "Avril"), may reorder a list, and capa needs an exact match.
        """
        source = self._dropdown_options(el)
        if not source:
            return
        # An empty reply keeps that option's source text
        options = [
            t if (t := translated.get(i, "")).strip() else option
            for i, option in enumerate(source)
        ]
        # Escaped quotes read back the way capa's parse_options reads them
        quoted = ("'" + option.replace("'", "\\'") + "'" for option in options)
        rebuilt = f"({','.join(quoted)})"
        # Read back as capa will: catches repeats and text the quoting can't
        # carry (a trailing backslash, a literal &#39;)
        if self._parse_options(rebuilt) != options:
            logger.warning(
                "Keeping the source options of the dropdown at %s: the "
                "translations repeat or can't be written as options: %r",
                el.getroottree().getpath(el),
                options,
            )
            return
        el.set("correct", options[source.index(el.get("correct"))])
        el.set("options", rebuilt)

    def extract_units(  # noqa: C901
        self, raw: str
    ) -> tuple[etree._Element | None, list[str], list[_TranslationUnitRef]]:
        """
        Parse markup and extract a list of dedicated translation units.

        The root is None, with no units, when the markup has no element at all.

        Returns:
            (root, units, refs)
            - root: parsed lxml element tree root
            - units: list of *core* strings to translate (trimmed, no outer ws)
            - refs: parallel list of references describing where each unit belongs
        """
        root = self.parse_or_none(raw)
        if root is None:
            return root, [], []

        units: list[str] = []
        refs: list[_TranslationUnitRef] = []
        answer_pattern = self._expected_answer_pattern(root)

        def add_unit(text: str, ref: _TranslationUnitRef) -> None:
            if text is None:
                return
            _leading, core, _trailing = self._split_preserve_outer_ws(text)
            if not core.strip():
                return
            if self._looks_like_nontranslatable(core):
                return
            protected: list[str] = []
            # shortcut: matched within one text piece, so an answer split by
            # inline markup ("<b>New</b> York") isn't protected; match across
            # an element's itertext() if courses format answers that way
            if answer_pattern:

                def to_placeholder(match: re.Match) -> str:
                    protected.append(match.group(0))
                    return ANSWER_PLACEHOLDER.format(len(protected) - 1)

                core = answer_pattern.sub(to_placeholder, core)
            # Store only core; outer whitespace is preserved on reinsertion
            units.append(core)
            refs.append(replace(ref, protected=tuple(protected)))

        tree = root.getroottree()

        for el in self._iter_elements(root):
            # Text node. A tail is the parent's text after this element closes,
            # so it is translated even when this element's own text is skipped.
            if el.text and self._should_translate_text_in_element(el):
                add_unit(el.text, _TranslationUnitRef("text", tree.getpath(el)))
            if el.tail:
                add_unit(el.tail, _TranslationUnitRef("tail", tree.getpath(el)))

            # Attribute values
            for attr_name, attr_val in list(el.attrib.items()):
                if not attr_val:
                    continue
                if not self._is_translatable_attr(attr_name):
                    continue
                _leading, core, _trailing = self._split_preserve_outer_ws(attr_val)
                if not core.strip():
                    continue
                if self._looks_like_nontranslatable(core):
                    continue
                add_unit(
                    attr_val,
                    _TranslationUnitRef("attr", tree.getpath(el), attr_name=attr_name),
                )

            if (options := self._dropdown_options(el)) is not None:
                xpath = tree.getpath(el)
                for index, option in enumerate(options):
                    add_unit(option, _TranslationUnitRef("option", xpath, option=index))

        return root, units, refs

    def apply_translations(  # noqa: C901
        self,
        root: etree._Element,
        refs: list[_TranslationUnitRef],
        translated_units: list[str],
    ) -> etree._Element:
        """
        Reinsert translated units back into the parsed DOM.

        `translated_units` must align 1:1 with `refs` from `extract_units()`.
        Leading/trailing whitespace from the original node/value is preserved.
        """
        if len(refs) != len(translated_units):
            raise ValueError("Translation unit count mismatch")  # noqa: TRY003, EM101

        tree = root.getroottree()
        # Here, not in extract_units, so read-only extraction doesn't log it
        for el in self._iter_elements(root):
            if self._is_dropdown(el) and self._dropdown_options(el) is None:
                logger.warning(
                    "Keeping the source options of the dropdown at %s: they "
                    "repeat, can't be read, or don't include its correct "
                    "answer: options=%r correct=%r",
                    tree.getpath(el),
                    el.get("options"),
                    el.get("correct"),
                )
        dropdowns: dict[str, dict[int, str]] = {}
        for ref, translated_unit in zip(refs, translated_units, strict=True):
            nodes = tree.xpath(ref.xpath)
            if not nodes:
                continue
            el = nodes[0]

            translated_core = self._restore_answers(translated_unit, ref.protected)
            if translated_core is None:
                # Keeping the source text keeps the answer the grader expects
                logger.warning(
                    "Translation dropped expected answer(s) %r at %s; keeping "
                    "the source text. LLM output: %r",
                    ref.protected,
                    ref.xpath,
                    translated_unit[:200],
                )
                continue

            if ref.kind == "text":
                orig = el.text or ""
                leading, _, trailing = self._split_preserve_outer_ws(orig)
                el.text = f"{leading}{translated_core}{trailing}"
            elif ref.kind == "tail":
                orig = el.tail or ""
                leading, _, trailing = self._split_preserve_outer_ws(orig)
                el.tail = f"{leading}{translated_core}{trailing}"
            elif ref.kind == "attr" and ref.attr_name:
                if ref.attr_name in el.attrib:
                    orig = el.attrib.get(ref.attr_name, "")
                    leading, _, trailing = self._split_preserve_outer_ws(orig)
                    el.attrib[ref.attr_name] = f"{leading}{translated_core}{trailing}"
            elif ref.kind == "option" and ref.option is not None:
                # Applied once every option of the dropdown is in
                dropdowns.setdefault(ref.xpath, {})[ref.option] = translated_core
        for xpath, translated in dropdowns.items():
            self._set_dropdown_options(tree.xpath(xpath)[0], translated)
        return root

    def serialize(self, root: etree._Element) -> str:
        """
        Serialize the DOM back to markup.

        For HTML parsing, lxml frequently wraps content in <html><body>.
        We extract the inner content of both <head> and <body> so that
        elements like <style> (which lxml hoists into <head>) are preserved.
        """
        if not self.is_xml:
            parts: list[str] = []

            head = root.find(".//head")
            if head is not None:
                if head.text:
                    parts.append(head.text)
                for child in head:
                    parts.append(  # noqa: PERF401
                        etree.tostring(child, encoding="unicode", method="html")
                    )

            body = root.find(".//body")
            if body is not None:
                if body.text:
                    parts.append(body.text)
                for child in body:
                    parts.append(  # noqa: PERF401
                        etree.tostring(child, encoding="unicode", method="html")
                    )

            if parts:
                return "".join(parts)

        return etree.tostring(
            root,
            encoding="unicode",
            method="xml" if self.is_xml else "html",
        )


def keeps_markup_structure(source: str, candidate: str, *, is_xml: bool) -> bool:
    """
    Whether candidate differs from source only in text that translation may
    change, so a validation pass can't drop an element or rewrite grading code.
    """
    helper = HtmlXmlTranslationHelper(is_xml=is_xml)
    try:
        return helper.locked_shape(source) == helper.locked_shape(candidate)
    except (etree.LxmlError, ValueError):
        return False


def parse_glossary_text(glossary_text: str) -> dict[str, str]:
    """
    Parse a glossary text blob into a dict[term, translation].

    Supports lines like:
      - 'term' -> 'translation'
    Ignores comments/blank lines and preserves original (un-normalized) strings.
    """
    if not glossary_text:
        return {}

    out: dict[str, str] = {}
    for raw_line in glossary_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        # Bullet prefix is optional
        if line.startswith("-"):
            line = line[1:].strip()

        # Split on the first arrow only
        if "->" not in line:
            continue
        left, right = (part.strip() for part in line.split("->", 1))
        if not left or not right:
            continue

        # Strip optional wrapping quotes
        left = left.strip("'\"").strip()
        right = right.strip("'\"").strip()
        if left:
            out[left] = right

    return out


def _normalize_for_glossary_match(value: str) -> str:
    """
    Normalize for matching:
    - trim outer whitespace
    - case-insensitive
    - collapse all whitespace runs (incl newlines) to a single space
    """
    # Collapse whitespace so multi-word glossary terms match across line breaks.
    return re.sub(r"\s+", " ", (value or "").strip().lower())


def filter_glossary_for_subtitles(
    subtitles: list[srt.Subtitle],
    glossary: dict[str, str],
) -> dict[str, str]:
    """
    Return only glossary entries whose terms appear in subtitle content.

    Matching rules:
    - case-insensitive
    - trims whitespace
    - collapses whitespace (so phrases match across subtitle newlines)
    - avoids partial-word false positives via non-word boundaries
      (e.g. 'art' won't match 'cart')
    """
    if not subtitles or not glossary:
        return {}

    corpus = _normalize_for_glossary_match(
        " ".join((s.content or "") for s in subtitles)
    )
    if not corpus:
        return {}

    # Compile patterns once per glossary entry (helps for large glossaries).
    compiled: list[tuple[str, str, re.Pattern[str]]] = []
    for term, translation in glossary.items():
        norm_term = _normalize_for_glossary_match(term)
        if not norm_term:
            continue
        compiled.append(
            (
                term,
                translation,
                re.compile(rf"(?<!\w){re.escape(norm_term)}(?!\w)"),
            )
        )

    return {
        term: translation
        for term, translation, pattern in compiled
        if pattern.search(corpus)
    }


def format_glossary_for_prompt(glossary: dict[str, str]) -> str:
    """
    Format a dict glossary to prompt-friendly lines.
    Keeps original keys/values; returns "" if empty.
    """
    if not glossary:
        return ""
    return "\n".join(f"- '{k}' -> '{v}'" for k, v in glossary.items())


def load_glossary(target_language: str, glossary_directory: str | None = None) -> str:
    """
    Load a glossary for the given language from the glossary directory.

    Args:
        target_language: Target language code
        glossary_directory: Path to glossary directory

    Returns:
        Glossary content as string, empty if not found or directory not provided
    """
    if not glossary_directory:
        return ""

    glossary_dir_path = Path(glossary_directory)
    if not glossary_dir_path.exists() or not glossary_dir_path.is_dir():
        logger.warning("Glossary directory not found: %s", glossary_dir_path)
        return ""

    glossary_file_path = glossary_dir_path / f"{target_language}.txt"
    if not glossary_file_path.exists():
        logger.warning(
            "Glossary file not found for language %s: %s",
            target_language,
            glossary_file_path,
        )
        return ""

    return glossary_file_path.read_text(encoding="utf-8-sig").strip()


def load_glossary_dict(
    target_language: str, glossary_directory: str | None = None
) -> dict[str, str]:
    """
    Load and parse the glossary file for a language into a dict.
    """
    return parse_glossary_text(load_glossary(target_language, glossary_directory))


class LanguageCode:
    """
    Utility class for handling language code conversions between
    Django/Open edX style and BCP47.
    """

    def __init__(self, lang_code):
        self.lang_code = lang_code

    def to_bcp47(self) -> str:
        """
        Convert Django / Open edX style language codes to BCP47.

        Examples:
            zh_HANS     -> zh-Hans
            zh_HANT     -> zh-Hant
            zh_HANS_CN  -> zh-Hans-CN
            en_US       -> en-US
            es_419      -> es-419
            pt_br       -> pt-BR
        """
        if not self.lang_code:
            return self.lang_code

        parts = self.lang_code.replace("_", "-").split("-")
        result = []
        for idx, part in enumerate(parts):
            if idx == 0:
                # Language
                result.append(part.lower())

            elif re.fullmatch(r"[A-Za-z]{4}", part):
                # Script (Hans, Hant, Latn, Cyrl, etc.)
                result.append(part.title())

            elif re.fullmatch(r"[A-Za-z]{2}", part):
                # Region i.e US, PK, CN
                result.append(part.upper())

            elif re.fullmatch(r"\d{3}", part):
                # Numeric region (419)
                result.append(part)

            else:
                # Variants/extensions
                result.append(part.lower())

        return "-".join(result)

    def to_django(self) -> str:
        """
        Convert BCP47 language tags to Django / Open edX style.

        Examples:
            zh-Hans     -> zh_HANS
            zh-Hant     -> zh_HANT
            zh-Hans-CN  -> zh_HANS_CN
            en-US       -> en_US
            es-419      -> es_419
            pt-BR       -> pt_BR
        """
        if not self.lang_code:
            return self.lang_code

        parts = self.lang_code.replace("_", "-").split("-")
        result = []

        for idx, part in enumerate(parts):
            if idx == 0:
                # Language
                result.append(part.lower())

            elif re.fullmatch(r"[A-Za-z]{4}", part):
                # Script
                result.append(part.upper())

            elif re.fullmatch(r"[A-Za-z]{2}", part):
                # Region
                result.append(part.upper())

            elif re.fullmatch(r"\d{3}", part):
                # Numeric region
                result.append(part)

            else:
                # Variants/extensions
                result.append(part.lower())

        return "_".join(result)
