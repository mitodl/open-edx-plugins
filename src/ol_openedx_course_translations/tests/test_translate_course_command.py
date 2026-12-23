"""translate_course: the prompt, and when the log row is written."""

import io
from unittest import mock

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError
from ol_openedx_course_translations.management.commands import translate_course
from ol_openedx_course_translations.models import CourseTranslationLog

SOURCE = "course-v1:QA+T+2026"
TARGET = "course-v1:QA+T.FR+2026"
STEPS = (
    "confirm",
    "_validate_source_course",
    "_export_source_course",
    "_translate_course_content_async",
    "_wait_and_report_tasks",
    "_write_translations_meta_file",
    "_import_translated_course",
)


@pytest.fixture
def steps(tmp_path):
    """The command with every step that touches the modulestore or Celery mocked."""
    with (
        mock.patch.multiple(
            translate_course.Command, **dict.fromkeys(STEPS, mock.DEFAULT)
        ) as mocks,
        mock.patch.object(
            translate_course, "create_translated_copy", return_value=tmp_path
        ),
        mock.patch.object(
            translate_course,
            "parse_and_validate_provider_spec",
            return_value=("openai", "gpt-5.2"),
        ),
    ):
        mocks["_export_source_course"].return_value = tmp_path / "export"
        mocks["_wait_and_report_tasks"].return_value = ["done"]
        yield mocks


def run(**options):
    out = io.StringIO()
    call_command(
        "translate_course",
        source_course_id=SOURCE,
        target_course_id=TARGET,
        target_language="fr",
        content_translation_provider="openai",
        srt_translation_provider="openai",
        stdout=out,
        **options,
    )
    return out.getvalue()


@pytest.mark.django_db
def test_yes_skips_the_prompt_and_logs_the_imported_course(steps):
    run(yes=True)

    steps["confirm"].assert_not_called()
    log = CourseTranslationLog.objects.get(source_course_id=SOURCE)
    assert f"Target course: {TARGET}" in log.command_stats


@pytest.mark.django_db
def test_without_yes_a_declined_prompt_changes_nothing(steps):
    steps["confirm"].return_value = False

    run()

    steps["confirm"].assert_called_once()
    steps["_import_translated_course"].assert_not_called()
    assert not CourseTranslationLog.objects.exists()


@pytest.mark.django_db
def test_a_failed_import_leaves_no_log_row(steps):
    steps["_import_translated_course"].side_effect = RuntimeError("import failed")

    with pytest.raises(CommandError, match="import failed"):
        run(yes=True)

    assert not CourseTranslationLog.objects.exists()


@pytest.mark.django_db
@pytest.mark.usefixtures("steps")
def test_a_failed_log_write_does_not_fail_an_imported_course():
    with mock.patch.object(
        CourseTranslationLog.objects, "create", side_effect=DatabaseError("db down")
    ):
        output = run(yes=True)

    assert "the translation log write failed" in output
    assert "Translation completed successfully" in output


@pytest.mark.django_db
@pytest.mark.usefixtures("steps")
def test_import_is_followed_by_a_dub_reswap():
    with mock.patch.object(translate_course.Command, "_reswap_dubs") as reswap:
        run(yes=True)
    reswap.assert_called_once()
    assert str(reswap.call_args.args[0]) == TARGET


@pytest.mark.django_db
def test_only_subtitles_needs_no_content_provider_and_is_logged(steps):
    with (
        mock.patch.object(
            translate_course.Command, "_translate_subtitles_only"
        ) as subtitles,
        mock.patch.object(translate_course, "modulestore") as store,
    ):
        store.return_value.has_course.return_value = True
        call_command(
            "translate_course",
            source_course_id=SOURCE,
            target_course_id=TARGET,
            target_language="fr",
            srt_translation_provider="openai",
            only="subtitles",
            yes=True,
            stdout=io.StringIO(),
        )
    subtitles.assert_called_once()
    steps["_import_translated_course"].assert_not_called()
    log = CourseTranslationLog.objects.get(source_course_id=SOURCE)
    assert f"Target course: {TARGET}" in log.command_stats
    # Only the SRT provider ran.
    assert log.srt_provider_name == "openai"
    assert log.content_provider_name == ""


@pytest.mark.django_db
@pytest.mark.usefixtures("steps")
def test_a_full_run_still_needs_both_providers():
    with pytest.raises(CommandError, match="content-translation-provider"):
        call_command(
            "translate_course",
            source_course_id=SOURCE,
            target_course_id=TARGET,
            target_language="fr",
            srt_translation_provider="openai",
            yes=True,
            stdout=io.StringIO(),
        )


@pytest.mark.django_db
@pytest.mark.usefixtures("steps")
def test_only_subtitles_rejects_a_missing_target_run():
    with (
        mock.patch.object(
            translate_course.Command, "_translate_subtitles_only"
        ) as subtitles,
        mock.patch.object(translate_course, "modulestore") as store,
    ):
        store.return_value.has_course.return_value = False
        with pytest.raises(CommandError, match="does not exist"):
            call_command(
                "translate_course",
                source_course_id=SOURCE,
                target_course_id=TARGET,
                target_language="fr",
                srt_translation_provider="openai",
                only="subtitles",
                yes=True,
                stdout=io.StringIO(),
            )
    subtitles.assert_not_called()
    assert not CourseTranslationLog.objects.exists()


@pytest.mark.django_db
def test_dub_with_missing_dubbing_settings_fails_before_translating(steps):
    with pytest.raises(CommandError, match="COURSE_DUBBING_OPENROUTER_API_KEY"):
        run(yes=True, dub=True)
    steps["_export_source_course"].assert_not_called()


@pytest.mark.django_db
def test_dub_with_settings_translates_then_queues_dubs(steps, settings):
    settings.COURSE_DUBBING = {
        "storage_bucket": "bucket",
        "mediaconvert_queue_arn": "q",
        "mediaconvert_role_arn": "r",
        "voices": {"fr": "fr-voice"},
    }
    settings.COURSE_DUBBING_OPENROUTER_API_KEY = "test-key"  # pragma: allowlist secret
    with mock.patch.object(translate_course.Command, "_queue_dubs") as queue_dubs:
        run(yes=True, dub=True)
        run(yes=True, dub=True, no_swap=True)
    assert steps["_export_source_course"].call_count == 2  # noqa: PLR2004
    assert [c.kwargs["swap"] for c in queue_dubs.call_args_list] == [True, False]


@pytest.mark.django_db
@pytest.mark.usefixtures("steps")
def test_no_swap_needs_dub():
    with pytest.raises(CommandError, match="--no-swap only applies with --dub"):
        run(yes=True, no_swap=True)
