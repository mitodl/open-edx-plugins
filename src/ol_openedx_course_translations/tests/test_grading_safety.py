"""Translation must leave what a problem grades against unchanged."""

from unittest import mock

import pytest
from ol_openedx_course_translations.providers.llm_providers import OpenAIProvider
from ol_openedx_course_translations.utils.constants import ANSWER_PLACEHOLDER
from ol_openedx_course_translations.utils.course_translations import (
    HtmlXmlTranslationHelper,
    keeps_markup_structure,
)

from ol_openedx_course_translations import tasks

CUSTOM_PROBLEM = """<problem>
<customresponse expect="yes">
<p>Type the word yes to agree.</p>
<textline label="Type yes"/>
<answer type="loncapa/python">
correct = ['correct'] if submission[0] == 'yes' else ['incorrect']
</answer>
</customresponse>
</problem>"""

CODE_PROBLEM = """<problem><coderesponse queuename="q"><p>Print the greeting.</p>
<codeparam><grader_payload>{"grader": "ps1/hello.py"}</grader_payload></codeparam>
</coderesponse></problem>"""


def translate(raw, fake_translate):
    """Run the helper's extract/apply round trip with a fake translator."""
    helper = HtmlXmlTranslationHelper(is_xml=True)
    root, units, refs = helper.extract_units(raw)
    root = helper.apply_translations(root, refs, [fake_translate(u) for u in units])
    return units, helper.serialize(root)


def test_grading_code_is_not_sent_for_translation():
    units, _ = translate(CUSTOM_PROBLEM, str)
    code_units, _ = translate(CODE_PROBLEM, str)
    tail_units, _ = translate(
        "<customresponse><answer>x = 1</answer>Explain why.</customresponse>", str
    )

    assert not any("submission" in unit for unit in units)
    assert code_units == ["Print the greeting."]
    # The text after a skipped element belongs to its parent
    assert tail_units == ["Explain why."]


@pytest.mark.parametrize(
    ("translation", "expected_text"),
    [
        ("⟦1⟧, pas ⟦0⟧", "York, pas New York"),
        ("⟦0⟧, pas York", "New York, not York"),
    ],
)
def test_every_answer_is_restored_or_none_is(translation, expected_text):
    raw = (
        '<problem><stringresponse answer="York"><additional_answer answer="New York"/>'
        "<p>New York, not York</p></stringresponse></problem>"
    )

    _, translated = translate(raw, lambda unit: translation if "⟦" in unit else unit)

    assert f"<p>{expected_text}</p>" in translated


@pytest.mark.parametrize(
    ("translation", "expected_text"),
    [
        ("Tapez le mot ⟦0⟧ pour accepter.", "Tapez le mot yes pour accepter."),
        # The LLM dropped the placeholder: the source text stays
        ("Tapez le mot oui pour accepter.", "Type the word yes to agree."),
    ],
)
def test_the_expected_answer_stays_in_the_question_text(translation, expected_text):
    units, translated = translate(
        CUSTOM_PROBLEM, lambda unit: translation if "⟦0⟧" in unit else unit
    )

    assert "Type the word ⟦0⟧ to agree." in units
    assert f"<p>{expected_text}</p>" in translated


@pytest.mark.parametrize(
    ("response", "text", "protected"),
    [
        ('<stringresponse answer="Paris">', "Paris or paris?", "⟦0⟧ or ⟦1⟧?"),
        (
            '<stringresponse answer="York"><additional_answer answer="New York"/>',
            "New York, not York",
            "⟦0⟧, not ⟦1⟧",
        ),
        # The longer answer wins where both start at the same word
        (
            '<stringresponse answer="York"><additional_answer answer="York City"/>',
            "York City",
            "⟦0⟧",
        ),
        # Old OLX: several answers joined by _or_, and an answer as element text
        ('<stringresponse answer="yes_or_no">', "Type yes or no", "Type ⟦0⟧ or ⟦1⟧"),
        (
            (
                '<stringresponse answer="York">'
                "<additional_answer>New York</additional_answer>"
            ),
            "Type New York or York",
            "Type ⟦0⟧ or ⟦1⟧",
        ),
        ('<stringresponse answer="Par.*" type="regexp">', "Paris", "Paris"),
        ('<stringresponse answer="a">', "Pick a city", "Pick a city"),
        ('<stringresponse answer="Paris">', "Parisian food", "Parisian food"),
    ],
)
def test_which_answers_are_protected(response, text, protected):
    raw = f"<problem>{response}<p>{text}</p></stringresponse></problem>"

    units, _ = translate(raw, str)

    assert protected in units


def test_an_expect_is_not_split_on_or():
    # capa only splits stringresponse answers; expect is one literal answer
    raw = (
        '<problem><customresponse expect="rock_or_roll"><p>Type rock_or_roll</p>'
        "</customresponse></problem>"
    )

    units, _ = translate(raw, str)

    assert units == ["Type ⟦0⟧"]


def test_a_customresponse_answer_attribute_is_protected_too():
    # capa grades against @answer when a customresponse has no @expect
    raw = (
        '<problem><customresponse cfn="check" answer="yes">'
        "<label>Type yes to continue</label></customresponse></problem>"
    )

    units, _ = translate(raw, str)

    assert units == ["Type ⟦0⟧ to continue"]


@pytest.mark.parametrize(
    ("candidate", "keeps"),
    [
        (CUSTOM_PROBLEM.replace("Type the word", "Tapez le mot"), True),
        # A validator that translates the answer the question quotes
        (CUSTOM_PROBLEM.replace("the word yes", "le mot oui"), False),
        # ... or quotes in a translatable attribute
        (
            CUSTOM_PROBLEM.replace('label="Type yes"', 'label="Tapez oui"'),
            False,
        ),
        (CUSTOM_PROBLEM.replace('expect="yes"', 'expect="oui"'), False),
        (CUSTOM_PROBLEM.replace("== 'yes'", "== 'oui'"), False),
        (CUSTOM_PROBLEM.replace('<textline label="Type yes"/>', ""), False),
        ("<problem><p>not closed</problem>", False),
    ],
)
def test_keeps_markup_structure(candidate, keeps):
    assert keeps_markup_structure(CUSTOM_PROBLEM, candidate, is_xml=True) is keeps


DROPDOWN = (
    "<problem><optionresponse>"
    "<optioninput options=\"('oui','l'eau')\" correct=\"l'eau\"/>"
    "</optionresponse>"
    '<script type="loncapa/python">x = 1<!-- note -->LIMIT = 5</script></problem>'
)


@pytest.mark.parametrize(
    "candidate",
    [
        # A validator may not touch a dropdown, even consistently
        DROPDOWN.replace("oui", "yes").replace("l'eau", "water"),
        DROPDOWN.replace('correct="l\'eau"', 'correct="oui"'),
        DROPDOWN.replace("'oui','l'eau'", "'Oui','L'eau'"),
        # Grading code after a comment
        DROPDOWN.replace("LIMIT = 5", "LIMIT = 0"),
    ],
)
def test_the_dropdown_and_grading_code_are_locked(candidate):
    assert not keeps_markup_structure(DROPDOWN, candidate, is_xml=True)


def test_validation_may_still_fix_the_text_around_a_dropdown():
    source = DROPDOWN.replace("<optionresponse>", "<optionresponse><p>Pick one.</p>")
    validated = source.replace("Pick one.", "Choisissez.")

    assert keeps_markup_structure(source, validated, is_xml=True)


MONTHS = (
    "<problem><optionresponse>"
    "<optioninput options=\"('January','April','May')\" correct=\"April\"/>"
    "</optionresponse></problem>"
)
FRENCH = {"January": "janvier", "April": "avril", "May": "mai"}


@pytest.mark.parametrize(
    ("translations", "expected"),
    [
        (FRENCH, "options=\"('janvier','avril','mai')\" correct=\"avril\""),
        # The answer written differently on its own can't happen: it is the
        # same translation of the same slot
        (
            {**FRENCH, "April": "Avril"},
            "options=\"('janvier','Avril','mai')\" correct=\"Avril\"",
        ),
        # An option sent back unchanged keeps its source text
        (
            {"January": "janvier", "May": "mai"},
            "options=\"('janvier','April','mai')\" correct=\"April\"",
        ),
        # ... and so does one the LLM answers with nothing
        (
            {**FRENCH, "April": ""},
            "options=\"('janvier','April','mai')\" correct=\"April\"",
        ),
    ],
)
def test_each_option_is_translated_in_its_own_slot(translations, expected):
    units, translated = translate(MONTHS, lambda unit: translations.get(unit, unit))

    # correct is never sent, and options go one by one, so the LLM can't
    # reorder them or write the answer differently
    assert units == ["January", "April", "May"]
    assert expected in translated


def test_an_option_that_isnt_sent_keeps_its_source_text():
    raw = MONTHS.replace("'April'", "'42'").replace('correct="April"', 'correct="42"')

    units, translated = translate(raw, lambda unit: FRENCH[unit])

    assert units == ["January", "May"]
    assert "options=\"('janvier','42','mai')\" correct=\"42\"" in translated


@pytest.mark.parametrize("answer", ["d'avril", "l'été", "students'", "'twas"])
def test_an_option_with_an_apostrophe_reads_back_as_capa_reads_it(answer):
    helper = HtmlXmlTranslationHelper(is_xml=True)
    root, units, refs = helper.extract_units(MONTHS)
    root = helper.apply_translations(
        root, refs, [{**FRENCH, "April": answer}[unit] for unit in units]
    )
    dropdown = root.find(".//optioninput")

    assert dropdown.get("correct") == answer
    assert helper._parse_options(dropdown.get("options")) == [  # noqa: SLF001
        "janvier",
        answer,
        "mai",
    ]


@pytest.mark.parametrize("answer", ["C:\\", "l&#39;eau", "mai"])
def test_options_that_cant_be_written_back_keep_the_source(answer, caplog):
    # A trailing backslash or a literal &#39; can't be quoted the way capa
    # reads options; "mai" would repeat another option
    _, translated = translate(MONTHS, lambda unit: {**FRENCH, "April": answer}[unit])

    assert "options=\"('January','April','May')\" correct=\"April\"" in translated
    assert "Keeping the source options" in caplog.text


def test_two_dropdowns_in_one_problem_each_keep_their_own_answer():
    raw = MONTHS.replace(
        "</optionresponse>",
        "</optionresponse><optionresponse><optioninput "
        "options=\"('Yes','No')\" correct=\"No\"/></optionresponse>",
    )

    _, translated = translate(
        raw, lambda unit: {**FRENCH, "Yes": "Oui", "No": "Non"}[unit]
    )

    assert "options=\"('janvier','avril','mai')\" correct=\"avril\"" in translated
    assert "options=\"('Oui','Non')\" correct=\"Non\"" in translated


REPEATED = (
    "<problem><optionresponse>"
    "<optioninput options=\"('yes','no','yes')\" correct=\"yes\"/>"
    "</optionresponse></problem>"
)


@pytest.mark.parametrize(
    "source",
    [
        REPEATED,
        MONTHS.replace('correct="April"', ""),
        # Two options that translate to the same word
        MONTHS,
    ],
)
def test_a_dropdown_kept_in_the_source_language_is_logged(source, caplog):
    _, translated = translate(source, lambda _unit: "oui")

    assert "oui" not in translated
    assert "Keeping the source options" in caplog.text


def test_validation_cant_move_the_answer_of_a_repeated_dropdown():
    # capa grades the source, so a validator can't move its answer either
    validated = REPEATED.replace('correct="yes"', 'correct="no"')

    assert not keeps_markup_structure(REPEATED, validated, is_xml=True)


def test_old_style_additional_answer_text_is_never_translated():
    raw = (
        '<problem><stringresponse answer="b">'
        "<additional_answer>a</additional_answer><textline/>"
        "</stringresponse></problem>"
    )

    units, _ = translate(raw, str)

    assert units == []
    assert not keeps_markup_structure(raw, raw.replace(">a<", ">un<"), is_xml=True)


TWO_PROMPTS = (
    '<problem><customresponse expect="yes"><p>Type yes</p><textline/>'
    '</customresponse><customresponse expect="no"><p>Type no</p><textline/>'
    "</customresponse></problem>"
)


@pytest.mark.parametrize(
    "candidate",
    [
        # Prompts swapped between the two responses
        TWO_PROMPTS.replace("Type yes", "TMP")
        .replace("Type no", "Type yes")
        .replace("TMP", "Type no"),
        # A case-sensitive grader would reject what the prompt now says
        TWO_PROMPTS.replace("Type yes", "Type YES"),
        # An input moved out of its response
        TWO_PROMPTS.replace(
            "<textline/></customresponse><customresponse",
            "</customresponse><textline/><customresponse",
            1,
        ),
    ],
)
def test_validation_rejects_answers_or_inputs_that_moved(candidate):
    assert not keeps_markup_structure(TWO_PROMPTS, candidate, is_xml=True)


LABELLED = (
    '<problem><customresponse expect="yes"><textline label="Type yes"/>'
    "Then submit.</customresponse></problem>"
)
TABLE = "<problem><p>Mean height</p><table><tr><td>3.2</td></tr></table></problem>"
COMMENTED = (
    '<problem><stringresponse answer="yes"><p>Type <!-- c --> yes now</p>'
    "<textline/></stringresponse></problem>"
)
MATH = (
    '<problem><math xmlns="http://www.w3.org/1998/Math/MathML"><mi>x</mi></math>'
    "</problem>"
)


@pytest.mark.parametrize(
    ("source", "candidate"),
    [
        # The answer moved from the input's label into the text after it
        (
            LABELLED,
            LABELLED.replace("Type yes", "Tapez oui").replace("submit.", "submit yes."),
        ),
        # lxml writes default-namespaced elements as *[n] in their path
        (MATH, MATH.replace("<mi>x</mi>", "<mo>x</mo>")),
        # Text after a comment is never translated, so it can't change either
        (
            COMMENTED,
            COMMENTED.replace("yes now", "oui now"),
        ),
        # Nor can numbers, which a problem's answer may be computed from
        (TABLE, TABLE.replace(">3.2<", ">4.2<")),
    ],
)
def test_validation_rejects_a_change_the_path_or_text_hides(source, candidate):
    assert not keeps_markup_structure(source, candidate, is_xml=True)


def test_validation_keeps_a_fix_to_a_hint_inside_an_additional_answer():
    source = (
        '<problem><stringresponse answer="blue"><additional_answer answer="navy">'
        "<correcthint>Navy is a shade.</correcthint></additional_answer>"
        "</stringresponse></problem>"
    )
    fixed = source.replace("is a shade.", "is a dark shade.")

    assert keeps_markup_structure(source, fixed, is_xml=True)


def test_a_course_update_validation_that_drops_an_element_is_discarded(tmp_path):
    updates = tmp_path / "updates.items.json"
    updates.write_text('[{"content": "<p>Hi</p><p>Bye</p>"}]', encoding="utf-8")
    provider = mock.Mock()
    provider.translate_text.side_effect = lambda text, *_args, **_kwargs: text
    provider.validate_translation.return_value = "<p>Salut</p>"

    with mock.patch.object(tasks, "get_translation_provider", return_value=provider):
        tasks.translate_info_updates_task.run(
            str(updates),
            "en",
            "fr",
            "openai",
            "gpt-5.2",
            translation_validation_provider_name="openai",
            translation_validation_model="gpt-5.2",
        )

    assert "Bye" in updates.read_text(encoding="utf-8")


HTML_PAGE = "<p>Hello there</p><script>var answer = 1;</script>"


@pytest.mark.parametrize(
    ("candidate", "keeps"),
    [
        ("<p>Bonjour</p><script>var answer = 1;</script>", True),
        ("<p>Bonjour</p><script>var answer = 2;</script>", False),
        ("<p>Bonjour</p>", False),
    ],
)
def test_keeps_html_structure(candidate, keeps):
    assert keeps_markup_structure(HTML_PAGE, candidate, is_xml=False) is keeps


@pytest.mark.parametrize(
    ("name", "source", "validated", "saved"),
    [
        # Text-only fix: kept
        (
            "problem.xml",
            CUSTOM_PROBLEM,
            CUSTOM_PROBLEM.replace("Type the word", "Tapez le mot"),
            True,
        ),
        # Grading code commented out: discarded
        (
            "problem.xml",
            CUSTOM_PROBLEM,
            CUSTOM_PROBLEM.replace("<answer", "<!--").replace("</answer>", "-->"),
            False,
        ),
        # An HTML page, which must be compared as HTML
        ("intro.html", "<p>Hello</p><p>Bye</p>", "<p>Bonjour</p><p>Salut</p>", True),
    ],
)
def test_only_a_text_only_validation_is_saved(tmp_path, name, source, validated, saved):
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    provider = mock.Mock()
    provider.translate_text.side_effect = lambda text, *_args, **_kwargs: text
    provider.validate_translation.return_value = validated

    with mock.patch.object(tasks, "get_translation_provider", return_value=provider):
        result = tasks.translate_file_task.run(
            str(path),
            "en",
            "fr",
            "openai",
            "gpt-5.2",
            "openai",
            "gpt-5.2",
            translation_validation_provider_name="openai",
            translation_validation_model="gpt-5.2",
        )

    assert result["status"] == "success"
    assert path.read_text(encoding="utf-8") == (validated if saved else source)


def test_batched_units_are_told_to_keep_placeholders():
    provider = OpenAIProvider("key", "gpt-5.2")
    with mock.patch.object(
        provider, "_call_llm", return_value=":::0:::\nTapez ⟦0⟧"
    ) as call:
        provider._batch_translate_units(["Type ⟦0⟧"], "fr", None)  # noqa: SLF001

    assert ANSWER_PLACEHOLDER.format(0) in call.call_args.args[0]


def test_a_unit_sent_on_its_own_is_told_to_keep_placeholders():
    # Units too long for a batch use the single-text prompt instead
    prompt = OpenAIProvider("key", "gpt-5.2")._get_text_system_prompt("fr")  # noqa: SLF001

    assert ANSWER_PLACEHOLDER.format(0) in prompt
