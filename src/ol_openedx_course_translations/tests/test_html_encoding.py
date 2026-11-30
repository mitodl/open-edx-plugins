"""Translating an HTML page keeps its non-ASCII characters intact."""

import pytest
from ol_openedx_course_translations.utils.course_translations import (
    HtmlXmlTranslationHelper,
)

# A superscript, an en dash, curly quotes and an accent
TEXT = "Fit: R² = 0.91 – see “Results”, café."  # noqa: RUF001


@pytest.mark.parametrize("is_xml", [False, True])
def test_non_ascii_text_survives_the_round_trip(is_xml):
    helper = HtmlXmlTranslationHelper(is_xml=is_xml)

    root, units, refs = helper.extract_units(f"<div><p>{TEXT}</p></div>")
    out = helper.serialize(helper.apply_translations(root, refs, units))

    assert units == [TEXT]
    assert TEXT in out
