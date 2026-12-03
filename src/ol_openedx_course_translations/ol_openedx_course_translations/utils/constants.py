"""Constants for course translation utilities."""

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

# Open edX-specific: only translatable on <optioninput>. `correct` is not
# translated on its own: it is set from the translated options afterwards
TRANSLATABLE_ATTRS_OPTIONINPUT_ONLY = {"options"}

# Stands in for a problem's expected answer while its text is translated, so
# the LLM never sees the word a learner has to type
ANSWER_PLACEHOLDER = "⟦{}⟧"

# Never translate these (names), even if user-facing-ish in some contexts
NEVER_TRANSLATE_ATTRS = {
    "id",
    "class",
    "name",
    "href",
    "src",
    "role",
    "type",
    "url_name",
    "filename",
}

XML_FORMAT_ATTR = "format"
