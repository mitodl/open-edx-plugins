"""
Management command to translate course content to a specified language.
"""

import hashlib
import json
import logging
import shutil
import tempfile
import time
from enum import StrEnum
from pathlib import Path

from celery import group
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError
from opaque_keys import InvalidKeyError
from opaque_keys.edx.locator import CourseLocator
from xmodule.contentstore.django import contentstore
from xmodule.modulestore import ModuleStoreEnum
from xmodule.modulestore.django import modulestore
from xmodule.modulestore.xml_exporter import (
    export_course_to_xml,
)
from xmodule.modulestore.xml_importer import (
    import_course_from_xml,
)

from ol_openedx_course_translations import tasks as translation_tasks
from ol_openedx_course_translations.dubbing import timing
from ol_openedx_course_translations.dubbing.api import (
    DubbingError,
    check_dubbable,
    course_source_video_ids,
    get_transcript,
    queue_course_dubs,
    save_transcript,
    swap_course,
)
from ol_openedx_course_translations.models import (
    CourseTranslationLog,
    DubbedVideoSwap,
)
from ol_openedx_course_translations.utils.constants import (
    ENGLISH_LANGUAGE_CODE,
    PROVIDER_MISTRAL,
)
from ol_openedx_course_translations.utils.course_translations import (
    LanguageCode,
    create_translated_copy,
    get_srt_output_filename,
    get_translatable_file_paths,
    get_translation_provider,
    parse_and_validate_provider_spec,
    translate_grading_policy,
    update_course_language_attribute,
)

logger = logging.getLogger(__name__)

# Task configuration
TASK_TIMEOUT_SECONDS = 3600 * 2  # 2 hour total timeout for all tasks
TASK_POLL_INTERVAL_SECONDS = 2  # Poll every 2 seconds for task completion
BATCH_SIZE = 20  # Process 20 tasks at a time

# constants
SRT_TRANSLATION_TASK_TYPE = "srt_translation"
FILE_TRANSLATION_TASK_TYPE = "file_translation"
SOURCE_COURSE_ID_ARG = "--source-course-id"
TARGET_COURSE_ID_ARG = "--target-course-id"
ONLY_CONTENT = "content"
ONLY_SUBTITLES = "subtitles"


class TaskStatus(StrEnum):
    SUCCESS = "success"
    SKIPPED = "skipped"
    FAILED = "failed"
    UNKNOWN = "unknown"


class Command(BaseCommand):
    """Translate given course content to the specified language."""

    help = (
        "Translate course content to the specified language.\n\n"
        "Exports the source course from the modulestore, translates its content,\n"
        "then imports the translated version into the target course.\n\n"
        "Configuration:\n"
        "All translation providers should be configured in TRANSLATIONS_PROVIDERS:\n"
        "{\n"
        '    "openai": {"api_key": "<KEY>", "default_model": "gpt-5.2"},\n'
        '    "gemini": {"api_key": "<KEY>",\n'
        '               "default_model": "gemini-3.1-pro-preview"},\n'
        '    "mistral": {"api_key": "<KEY>", "default_model": "mistral-large-latest"}\n'
        "}\n\n"
        "The azure provider has no api_key. It is added to TRANSLATIONS_PROVIDERS\n"
        "from the AZURE_OPENAI_ENDPOINT, AZURE_OPENAI_API_VERSION and\n"
        "AZURE_OPENAI_DEFAULT_DEPLOYMENT settings, and authenticates with an\n"
        "Entra ID token from DefaultAzureCredential.\n"
    )

    def __init__(self, *args, **kwargs):
        """Initialize the command with empty task list."""
        super().__init__(*args, **kwargs)
        self.tasks = []
        self.translated_course_dir = None
        self.content_provider_name = None
        self.content_model = None
        self.srt_provider_name = None
        self.srt_model = None
        self.content_glossary = None
        self.srt_glossary = None
        self.keep_failure = False
        self.translation_validation_provider_name = None
        self.translation_validation_model = None
        self.grading_type_mapping: dict[str, str] = {}
        self.batch_size = BATCH_SIZE
        self.only = None

    def add_arguments(self, parser) -> None:
        """Entry point for subclassed commands to add custom arguments."""
        parser.add_argument(
            "--source-language",
            dest="source_language",
            default="en",
            help=(
                "Specify the source language of the course content "
                "in ISO format, e.g. `en` for English."
            ),
        )
        parser.add_argument(
            "--target-language",
            dest="target_language",
            required=True,
            help=(
                "Specify the language code in ISO format "
                "to translate the course content into. e.g `ar` for Arabic"
            ),
        )
        parser.add_argument(
            SOURCE_COURSE_ID_ARG,
            dest="source_course_id",
            required=True,
            help=(
                "Course key for the source course to export and translate. "
                "Format: course-v1:ORG+COURSE+RUN"
            ),
        )
        parser.add_argument(
            TARGET_COURSE_ID_ARG,
            dest="target_course_id",
            required=True,
            help=(
                "Course key for the destination course where the translated content "
                "will be imported. Format: course-v1:ORG+COURSE+RUN. "
                "The course will be created automatically if it does not exist."
            ),
        )
        parser.add_argument(
            "--content-translation-provider",
            dest="content_translation_provider",
            help=(
                "Translation provider for content (XML/HTML and text); "
                "required unless --only subtitles. "
                "Format: 'PROVIDER' or 'PROVIDER/MODEL' "
                "(e.g., 'openai', 'openai/gpt-5.2', 'gemini', 'gemini/gemini-3.1-pro-preview'). "  # noqa: E501
                "If model is not specified, uses the default model from settings."
            ),
        )
        parser.add_argument(
            "--srt-translation-provider",
            dest="srt_translation_provider",
            help=(
                "Translation provider for SRT subtitles; required unless "
                "--only content. "
                "Format: 'PROVIDER' or 'PROVIDER/MODEL' "
                "(e.g., 'openai', 'openai/gpt-5.2', 'gemini', 'gemini/gemini-3.1-pro-preview'). "  # noqa: E501
                "If model is not specified, uses the default model from settings."
            ),
        )
        parser.add_argument(
            "--translation-validation-provider",
            dest="translation_validation_provider",
            required=False,
            help=(
                "Optional provider to validate and fix the generated content translations by the primary provider. "  # noqa: E501
                "Format: 'PROVIDER', or 'PROVIDER/MODEL' "
                "(e.g., 'openai', 'openai/gpt-5.2', 'gemini', 'gemini/gemini-3.1-pro-preview'). "  # noqa: E501
                "If omitted, no post-translation validation is performed."
            ),
        )
        parser.add_argument(
            "--content-glossary",
            dest="content_glossary",
            required=False,
            help=(
                "Path to glossary directory for content (XML/HTML and text) "
                "translation. Should contain language-specific glossary files."
            ),
        )
        parser.add_argument(
            "--srt-glossary",
            dest="srt_glossary",
            required=False,
            help=(
                "Path to glossary directory for SRT subtitle translation. "
                "Should contain language-specific glossary files."
            ),
        )
        parser.add_argument(
            "--batch-size",
            dest="batch_size",
            type=int,
            required=False,
            default=BATCH_SIZE,
            help=(
                "Number of translation tasks to run concurrently per batch. "
                f"Defaults to {BATCH_SIZE}. SRT tasks are still forced to a "
                "batch size of 1 when using the Mistral provider, regardless "
                "of this setting."
            ),
        )
        parser.add_argument(
            "--keep_failure",
            dest="keep_failure",
            required=False,
            default=False,
            action="store_true",
            help=("Keep failed translation files instead of deleting them."),
        )
        parser.add_argument(
            "--only",
            choices=[ONLY_CONTENT, ONLY_SUBTITLES],
            help=(
                "Translate only course content (keeping existing subtitles) or "
                "only subtitles. 'subtitles' re-translates the source-language "
                "VAL transcripts of the target run's videos and writes them straight "
                "to VAL, with no export or import. Default: both."
            ),
        )
        parser.add_argument(
            "--dub",
            action="store_true",
            help=(
                "Queue AI dubs for the target run's videos afterwards (dubs made "
                "from an older translation are re-dubbed, stuck ones resumed), "
                "and swap the videos to them once all are done."
            ),
        )
        parser.add_argument(
            "--no-swap",
            action="store_true",
            help=(
                "With --dub: don't swap the videos when the dubs are done; "
                "swap later with swap_dubbed_videos"
            ),
        )
        parser.add_argument(
            "--yes",
            action="store_true",
            help="Skip the confirmation prompt, for runs with no one to answer it.",
        )

    def handle(self, **options) -> None:  # noqa: PLR0915, PLR0912, C901
        """Handle the translate_course command."""
        try:
            start_time = time.perf_counter()

            source_course_key = self._parse_course_key(
                options["source_course_id"], SOURCE_COURSE_ID_ARG
            )
            target_course_key = self._parse_course_key(
                options["target_course_id"], TARGET_COURSE_ID_ARG
            )

            if not options["yes"] and not self.confirm(
                source_course_key, target_course_key
            ):
                self.stdout.write(self.style.WARNING("Operation cancelled."))
                return
            self.stdout.write("Proceeding...")

            source_language = options["source_language"]
            target_language = options["target_language"]

            # Currently we only support English as source language
            # because of the complexity of handling multiple source
            # languages and the fact that most courses are in English.
            # We can add support for more source languages in the future
            # if needed, but it will require additional validation and
            # testing to ensure quality translations. For now, we enforce
            # this constraint to focus on delivering high-quality
            # translations from English to supported target languages.
            if source_language != ENGLISH_LANGUAGE_CODE:
                error_msg = (
                    f"Source language '{source_language}' is not supported. "
                    f"Only `en` is supported as source language at this time."
                )
                raise CommandError(error_msg)  # noqa: TRY301

            if target_language not in settings.COURSE_TRANSLATIONS_SUPPORTED_LANGUAGES:
                error_msg = (
                    f"Target language '{target_language}' is not supported. "
                    f"Supported languages: {', '.join(settings.COURSE_TRANSLATIONS_SUPPORTED_LANGUAGES.keys())}"  # noqa: E501
                )
                raise CommandError(error_msg)  # noqa: TRY301

            content_provider_spec = options["content_translation_provider"]
            srt_provider_spec = options["srt_translation_provider"]
            only = options.get("only")
            if not content_provider_spec and only != ONLY_SUBTITLES:
                msg = (
                    "--content-translation-provider is required unless --only subtitles"
                )
                raise CommandError(msg)  # noqa: TRY301
            if not srt_provider_spec and only != ONLY_CONTENT:
                msg = "--srt-translation-provider is required unless --only content"
                raise CommandError(msg)  # noqa: TRY301
            if options.get("no_swap") and not options.get("dub"):
                msg = "--no-swap only applies with --dub"
                raise CommandError(msg)  # noqa: TRY301
            if only == ONLY_SUBTITLES and not modulestore().has_course(
                target_course_key
            ):
                # Subtitles-only edits an existing run; a typo would do nothing.
                msg = f"Target course {target_course_key} does not exist"
                raise CommandError(msg)  # noqa: TRY301
            # A mode that skips one kind of translation needs no provider for it.
            content_provider_spec = content_provider_spec or srt_provider_spec
            srt_provider_spec = srt_provider_spec or content_provider_spec
            translation_validation_provider_spec = options.get(
                "translation_validation_provider"
            )
            self.content_glossary = options.get("content_glossary")
            self.srt_glossary = options.get("srt_glossary")
            self.keep_failure = options.get("keep_failure", False)

            batch_size = options.get("batch_size", BATCH_SIZE)
            if batch_size < 1:
                error_msg = f"--batch-size must be at least 1, got {batch_size}."
                raise CommandError(error_msg)  # noqa: TRY301
            self.batch_size = batch_size

            # Parse and validate provider specifications (includes validation)
            content_provider_name, content_model = parse_and_validate_provider_spec(
                content_provider_spec
            )
            srt_provider_name, srt_model = parse_and_validate_provider_spec(
                srt_provider_spec
            )
            translation_validation_provider_name = None
            translation_validation_model = None
            if translation_validation_provider_spec:
                (
                    translation_validation_provider_name,
                    translation_validation_model,
                ) = parse_and_validate_provider_spec(
                    translation_validation_provider_spec
                )
            if options.get("dub"):
                # Before the translation, not after it: a missing key would
                # otherwise only show once the whole course is translated.
                try:
                    check_dubbable(target_course_key, target_language)
                except DubbingError as error:
                    raise CommandError(str(error)) from error

            # Log the resolved configuration
            self.stdout.write(f"Source course: {source_course_key}")
            self.stdout.write(f"Target course: {target_course_key}")
            if content_model:
                self.stdout.write(
                    f"Content provider: {content_provider_name}/{content_model}"
                )
            else:
                self.stdout.write(f"Content provider: {content_provider_name}")

            if srt_model:
                self.stdout.write(f"SRT provider: {srt_provider_name}/{srt_model}")
            else:
                self.stdout.write(f"SRT provider: {srt_provider_name}")

            if translation_validation_provider_name:
                if translation_validation_model:
                    self.stdout.write(
                        "Content translation validation provider: "
                        f"{translation_validation_provider_name}/{translation_validation_model}"
                    )
                else:
                    self.stdout.write(
                        f"Content translation validation provider: {translation_validation_provider_name}"  # noqa: E501
                    )

            # Validate that the source course exists
            self._validate_source_course(source_course_key)

            # Store provider names and models
            self.content_provider_name = content_provider_name
            self.content_model = content_model
            self.srt_provider_name = srt_provider_name
            self.srt_model = srt_model
            self.translation_validation_provider_name = (
                translation_validation_provider_name
            )
            self.translation_validation_model = translation_validation_model

            # Resolve base directory from settings (string) and ensure it exists
            base_dir_setting = getattr(
                settings,
                "COURSE_TRANSLATIONS_BASE_DIR",
                "/openedx/data/course_translations",
            )
            course_translations_base_dir = Path(base_dir_setting)
            course_translations_base_dir.mkdir(parents=True, exist_ok=True)

            self.only = options.get("only")
            if self.only == ONLY_SUBTITLES:
                self._translate_subtitles_only(
                    target_course_key,
                    source_language,
                    target_language,
                    course_translations_base_dir,
                )
                # Logged like a full run, so the admin's dub and swap actions
                # can find this target run.
                try:
                    self._add_translation_log_entry(
                        source_language=source_language,
                        target_language=target_language,
                        command_stats=[
                            "Subtitles only (no export or import)",
                            f"Target course: {target_course_key}",
                        ],
                        source_course_id=source_course_key,
                    )
                except DatabaseError:
                    logger.exception("Subtitles saved, but the log write failed")
                if options.get("dub"):
                    self._queue_dubs(
                        target_course_key,
                        target_language,
                        swap=not options.get("no_swap"),
                    )
                return

            # Export source course OLX directly into a temp directory.
            # Using export_course_to_xml (the same underlying function that the
            # export_olx management command calls) to avoid a tar/extract round-trip
            # and to control the output directory name ("course") so that the
            # existing translation pipeline (_translate_course_content_async) can
            # find course_dir / "course" without additional discovery logic.
            export_dir = self._export_source_course(
                source_course_key, course_translations_base_dir
            )

            # Create translated copy under the same base directory
            translated_course_dir = create_translated_copy(export_dir, target_language)

            # Store for cleanup on failure
            self.translated_course_dir = translated_course_dir

            # Remove the export directory now that we have a translated copy
            if export_dir.exists():
                shutil.rmtree(export_dir)

            # Translate content asynchronously
            self._translate_course_content_async(
                translated_course_dir, source_language, target_language
            )

            # Wait for all tasks and report status
            command_stats = self._wait_and_report_tasks()
            total_time_taken_msg = (
                f"Command finished in: {time.perf_counter() - start_time:.2f} seconds."
            )
            self.stdout.write(self.style.SUCCESS(total_time_taken_msg))
            command_stats.append(total_time_taken_msg)
            # The log has no target course column, so its stats name it
            command_stats.append(f"Target course: {target_course_key}")

            # Write translations metadata into the translated course output
            self._write_translations_meta_file(
                course_dir=translated_course_dir,
                source_language=source_language,
                target_language=target_language,
                command_stats=command_stats,
                command_options=options,
                source_course_id=source_course_key,
            )

            # Import translated content into the target course, creating it if needed
            self._import_translated_course(translated_course_dir, target_course_key)

            # Logged only once the import succeeds, so a row means a translated
            # course. The course is in place by now, so a failed write must not
            # report the run as failed and invite a second translation.
            try:
                self._add_translation_log_entry(
                    source_language=source_language,
                    target_language=target_language,
                    command_stats=command_stats,
                    source_course_id=source_course_key,
                )
            except DatabaseError:
                logger.exception(
                    "Course imported, but the translation log write failed"
                )
                self.stdout.write(
                    self.style.WARNING(
                        "Course imported, but the translation log write failed."
                    )
                )

            # Clean up the translated working directory
            if self.translated_course_dir and self.translated_course_dir.exists():
                shutil.rmtree(self.translated_course_dir)

            # The import brought back the source videos on any block that had
            # been swapped to a dub, so swap again.
            self._reswap_dubs(target_course_key, target_language)
            if options.get("dub"):
                self._queue_dubs(
                    target_course_key,
                    target_language,
                    swap=not options.get("no_swap"),
                )

            success_msg = (
                f"Translation completed successfully. "
                f"Imported into target course: {target_course_key}"
            )
            self.stdout.write(self.style.SUCCESS(success_msg))

        except Exception as e:
            logger.exception("Translation failed")

            # Cleanup translated course directory on failure
            if (
                self.translated_course_dir
                and self.translated_course_dir.exists()
                and not self.keep_failure
            ):
                self.stdout.write(
                    self.style.WARNING(
                        f"Cleaning up translated course directory: {self.translated_course_dir}"  # noqa: E501
                    )
                )
                shutil.rmtree(self.translated_course_dir)

            error_msg = f"Translation failed: {e}"
            raise CommandError(error_msg) from e

    def confirm(
        self, source_course_id: CourseLocator, target_course_id: CourseLocator
    ) -> bool:
        while True:
            answer = (
                input(
                    f"\n\nYou selected the source course ID {source_course_id}, "
                    f"and the target course ID {target_course_id}. A new target course "
                    f"will be created if it does not exist or existing course will be "
                    f"updated with the translated content if it already exists. "
                    f"\n\nPlease confirm: y/n."
                )
                .strip()
                .lower()
            )

            if answer in ("y", "yes"):
                return True

            if answer in ("", "n", "no"):
                return False

            self.stdout.write("Please enter 'y' or 'n'.")

    def _parse_course_key(self, key_str: str, arg_name: str) -> CourseLocator:
        """
        Parse a course key string into a CourseLocator.

        Args:
            key_str: Course key string (e.g., course-v1:ORG+COURSE+RUN)
            arg_name: Argument name for error messages

        Returns:
            Parsed CourseLocator

        Raises:
            CommandError: If the key string is invalid
        """
        try:
            return CourseLocator.from_string(key_str)
        except InvalidKeyError as e:
            error_msg = (
                f"Invalid course key for {arg_name}: '{key_str}'. "
                "Expected format: course-v1:ORG+COURSE+RUN"
            )
            raise CommandError(error_msg) from e

    def _validate_source_course(self, source_course_key: CourseLocator) -> None:
        """
        Validate that the source course exists in the modulestore.

        Args:
            source_course_key: Course key to validate

        Raises:
            CommandError: If the course does not exist
        """
        course = modulestore().get_course(source_course_key)
        if course is None:
            error_msg = (
                f"Source course not found: '{source_course_key}'. "
                "Please verify that the course key and course exists."
            )
            raise CommandError(error_msg)

    def _export_source_course(
        self, source_course_key: CourseLocator, base_dir: Path
    ) -> Path:
        """
        Export the source course OLX into a temporary directory under base_dir.

        The exported directory will contain a 'course' subdirectory with the full
        OLX tree, matching the structure that (:meth:`_translate_course_content_async`)
        expects.

        Args:
            source_course_key: Course key to export
            base_dir: Parent directory under which to create the export temp dir

        Returns:
            Path to the export directory (contains a 'course/' subdirectory inside)

        Raises:
            CommandError: If the export fails
        """
        export_dir = Path(tempfile.mkdtemp(dir=base_dir))
        try:
            self.stdout.write(f"Exporting source course {source_course_key} ...")
            # export_course_to_xml writes into export_dir/course/ so that
            # the output directory name is always "course", consistent with
            # what _translate_course_content_async expects.
            export_course_to_xml(
                modulestore(),
                contentstore(),
                source_course_key,
                str(export_dir),
                "course",
            )

            exported_course_dir = export_dir / "course"
            if not exported_course_dir.is_dir():
                error_msg = (
                    f"Export did not create expected directory: {exported_course_dir}"
                )
                raise CommandError(error_msg)  # noqa: TRY301
        except Exception as e:
            shutil.rmtree(export_dir, ignore_errors=True)
            error_msg = f"Failed to export source course '{source_course_key}': {e}"
            raise CommandError(error_msg) from e

        self.stdout.write(
            self.style.SUCCESS(f"Course exported to: {export_dir / 'course'}")
        )
        return export_dir

    def _import_translated_course(
        self, translated_course_dir: Path, target_course_key: CourseLocator
    ) -> None:
        """
        Import translated OLX into the target course, creating it if it does not exist.

        Uses import_course_from_xml from xmodule directly so we can specify
        target_id and create_if_not_present — capabilities not exposed by the
        cms import management command.

        Args:
            translated_course_dir: Directory containing translated OLX under 'course/'
            target_course_key: Destination course key

        Raises:
            CommandError: If the import fails
        """
        self.stdout.write(
            f"Importing translated content into target course {target_course_key} ..."
        )
        try:
            course_items = import_course_from_xml(
                modulestore(),
                ModuleStoreEnum.UserID.mgmt_command,
                str(translated_course_dir),  # data_dir
                ["course"],  # source_dirs — matches the "course" subdir we exported
                load_error_blocks=False,
                static_content_store=contentstore(),
                target_id=target_course_key,
                verbose=True,
                create_if_not_present=True,
            )
        except Exception as e:
            error_msg = (
                f"Failed to import translated content into '{target_course_key}': {e}"
            )
            raise CommandError(error_msg) from e

        if not course_items:
            error_msg = (
                f"Import into '{target_course_key}' returned no course items. "
                "The import may have failed silently — check the CMS logs."
            )
            raise CommandError(error_msg)

        self.stdout.write(
            self.style.SUCCESS(
                f"Successfully imported translated content into: {target_course_key}"
            )
        )

    def _translate_course_content_async(
        self, course_dir: Path, source_language: str, target_language: str
    ) -> None:
        """
        Translate all course content using Celery tasks.

        Args:
            course_dir: Path to the course directory
            source_language: Source language code
            target_language: Target language code

        Raises:
            CommandError: If course directory is not found
        """
        course_directory = course_dir / "course"

        if not course_directory.exists() or not course_directory.is_dir():
            error_msg = f"Course directory not found: {course_directory}"
            raise CommandError(error_msg)

        # Update language attributes in course XML, doing this
        # because tasks can override the XML files
        update_course_language_attribute(course_directory, target_language)

        # Collect all tasks
        self.tasks = []

        # Translate grading policies synchronously first and collect the type
        # mapping so that XML file tasks can use consistent translations for the
        # `format` attribute.
        self._translate_grading_policies_sync(course_dir, target_language)

        # Add translation tasks for files in course directory
        self._add_file_translation_tasks(
            course_directory, source_language, target_language, recursive=False
        )

        # Add translation tasks for target subdirectories
        for target_dir_name in settings.COURSE_TRANSLATIONS_TARGET_DIRECTORIES:
            target_directory = course_directory / target_dir_name
            if target_directory.exists() and target_directory.is_dir():
                self._add_file_translation_tasks(
                    target_directory, source_language, target_language, recursive=True
                )

        # Add tasks for policy.json files
        self._add_policy_json_tasks(course_dir, target_language)

        # Add task for info/updates.items.json file
        self._add_info_updates_task(course_dir, source_language, target_language)

    def _add_file_translation_tasks(
        self,
        directory_path: Path,
        source_language: str,
        target_language: str,
        *,
        recursive: bool = False,
    ) -> None:
        """
        Add Celery tasks for file translation to the task list.

        Args:
            directory_path: Path to directory containing files to translate
            source_language: Source language code
            target_language: Target language code
            recursive: Whether to search for files recursively
        """
        translatable_file_paths = get_translatable_file_paths(
            directory_path, recursive=recursive
        )
        source_srt_suffix = f"-{LanguageCode(source_language).to_bcp47()}.srt"

        for file_path in translatable_file_paths:
            if file_path.suffix == ".srt" and self.only == ONLY_CONTENT:
                continue
            if file_path.suffix == ".srt" and not file_path.name.endswith(
                source_srt_suffix
            ):
                logger.info("Skipping non-source-language SRT file: %s", file_path)
                continue

            # Tag SRT tasks separately so we can throttle them for Mistral.
            task_type = (
                SRT_TRANSLATION_TASK_TYPE
                if file_path.suffix == ".srt"
                else FILE_TRANSLATION_TASK_TYPE
            )
            task = translation_tasks.translate_file_task.s(
                str(file_path),
                source_language,
                target_language,
                self.content_provider_name,
                self.content_model,
                self.srt_provider_name,
                self.srt_model,
                self.content_glossary,
                self.srt_glossary,
                self.translation_validation_provider_name,
                self.translation_validation_model,
                self.grading_type_mapping or None,
            )
            self.tasks.append((task_type, str(file_path), task))
            logger.info("Added translation task for: %s", file_path)

    def _translate_subtitles_only(
        self,
        target_course_key: CourseLocator,
        source_language: str,
        target_language: str,
        base_dir: Path,
    ) -> None:
        """
        Re-translate the target run's subtitles and write them to VAL.

        The target run shares its videos (and their VAL transcripts) with the
        source run, so each video's source-language transcript is translated
        with the same SRT task as a full run and saved as the target language
        transcript of the same video. Nothing is exported or imported.
        """
        source_code = LanguageCode(source_language).to_bcp47()
        target_code = LanguageCode(target_language).to_bcp47()
        work_dir = Path(tempfile.mkdtemp(prefix="subtitles_", dir=base_dir))
        keep_work_dir = False
        try:
            # Files are named by position, not by video id: a block's
            # edx_video_id is free text and must not become a path.
            sources = {}
            for index, video_id in enumerate(
                course_source_video_ids(target_course_key)
            ):
                transcript = get_transcript(video_id, source_code)
                if transcript is None:
                    self.stdout.write(f"No {source_code} transcript: {video_id}")
                    continue
                path = work_dir / f"video{index}-{source_code}.srt"
                # VAL may store SJSON; the SRT task needs SRT.
                path.write_text(
                    timing.render_srt(timing.cues_from_transcript(transcript)),
                    encoding="utf-8",
                )
                sources[video_id] = work_dir / get_srt_output_filename(
                    path.name, target_code
                )
            self._add_file_translation_tasks(work_dir, source_language, target_language)
            try:
                self._wait_and_report_tasks()
            finally:
                # A failed task raises; keep the translations already paid for.
                untranslated, unsaved = self._save_finished_transcripts(
                    sources, target_code
                )
                # Kept even when a task failure is about to propagate.
                keep_work_dir = bool(unsaved)
            written = len(sources) - len(untranslated) - len(unsaved)
            self.stdout.write(
                self.style.SUCCESS(
                    f"Wrote {written} {target_code} transcripts "
                    f"to VAL for {target_course_key}."
                )
            )
            if untranslated:
                self.stdout.write(
                    self.style.WARNING(f"Not translated: {', '.join(untranslated)}")
                )
            if unsaved:
                # The paid translations are kept for a manual retry.
                kept = ", ".join(f"{v} ({sources[v]})" for v in unsaved)
                msg = f"Translated but not saved to VAL (files kept): {kept}"
                raise CommandError(msg)
        finally:
            if not keep_work_dir:
                shutil.rmtree(work_dir, ignore_errors=True)

    @staticmethod
    def _save_finished_transcripts(
        sources: dict, target_code: str
    ) -> tuple[list[str], list[str]]:
        """
        Write each translated SRT to VAL.

        Returns the videos left untranslated and those whose VAL write failed.
        """
        untranslated, unsaved = [], []
        for video_id, output in sources.items():
            if not output.exists():
                untranslated.append(video_id)
                continue
            try:
                save_transcript(video_id, target_code, output.read_bytes())
            except Exception:
                # Runs in a finally: never hide the error that got us here.
                logger.exception("Saving the transcript of %s failed", video_id)
                unsaved.append(video_id)
        return untranslated, unsaved

    def _reswap_dubs(self, course_key: CourseLocator, target_language: str) -> None:
        """Swap dubs back in after an import brought the source videos back."""
        try:
            # Only the videos swapped now: undo drops or deactivates a run's
            # swap rows, and dubs held back (e.g. with --no-swap) stay out.
            source_ids = list(
                DubbedVideoSwap.objects.filter(
                    course_id=course_key, active=True
                ).values_list("dubbed_video__source_edx_video_id", flat=True)
            )
            if not source_ids:
                return
            counts = swap_course(
                course_key, language=target_language, source_ids=source_ids
            )
        except Exception:
            # The course itself is in place; a failed swap must not fail the run.
            logger.exception("Re-swapping dubs after import failed")
            self.stdout.write(
                self.style.WARNING("Re-swapping dubs failed; run swap_dubbed_videos.")
            )
            return
        if counts["swapped"]:
            self.stdout.write(f"Re-swapped dubs: {dict(counts)}")

    def _queue_dubs(
        self, course_key: CourseLocator, target_language: str, *, swap: bool = True
    ) -> None:
        try:
            counts = queue_course_dubs(
                course_key, language=target_language, force=True, swap=swap
            )
        except Exception as error:
            # Runs after the translation: a dubbing problem must not fail the run.
            logger.exception("Queueing dubs failed")
            self.stdout.write(self.style.WARNING(f"Dubbing not queued: {error}"))
            return
        self.stdout.write(f"Dubbing: {dict(counts)}")

    def _translate_grading_policies_sync(
        self, course_dir: Path, target_language: str
    ) -> None:
        """
        Translate grading_policy.json synchronously in the current thread.

        Translations are performed immediately so that the resulting grading type
        mapping is available before XML file tasks are queued.  The mapping is
        stored in ``self.grading_type_mapping`` and passed to each file task so
        that the ``format`` attribute in XML content files uses the same
        translation as the grading policy ``type`` field.

        Args:
            course_dir: Path to the course directory
            target_language: Target language code
        """
        course_policies_dir = course_dir / "course" / "policies"

        if not course_policies_dir.exists():
            return

        provider = get_translation_provider(
            self.content_provider_name, self.content_model
        )

        for policy_child_dir in course_policies_dir.iterdir():
            if not policy_child_dir.is_dir():
                continue

            grading_policy_file = policy_child_dir / "grading_policy.json"
            if not grading_policy_file.exists():
                continue

            logger.info(
                "Translating grading policy synchronously: %s", grading_policy_file
            )
            try:
                type_mapping = translate_grading_policy(
                    grading_policy_file,
                    target_language,
                    provider,
                    self.content_glossary,
                )
                for original, translated in type_mapping.items():
                    existing = self.grading_type_mapping.get(original)
                    if existing and existing != translated:
                        logger.warning(
                            "Conflicting grading type mapping for %r: "
                            "existing=%r, new=%r (from %s). Using new value.",
                            original,
                            existing,
                            translated,
                            grading_policy_file,
                        )
                self.grading_type_mapping.update(type_mapping)
                self.stdout.write(
                    self.style.SUCCESS(f"✓ grading_policy: {grading_policy_file}")
                )
            except Exception as e:
                logger.exception(
                    "Failed to translate grading policy %s", grading_policy_file
                )
                error_msg = (
                    f"Translation failed for grading policy {grading_policy_file}: {e}"
                )
                raise CommandError(error_msg) from e

    def _add_policy_json_tasks(self, course_dir: Path, target_language: str) -> None:
        """
        Add Celery tasks for policy.json translation to the task list.

        Args:
            course_dir: Path to the course directory
            target_language: Target language code
        """
        course_policies_dir = course_dir / "course" / "policies"

        if not course_policies_dir.exists():
            return

        for policy_child_dir in course_policies_dir.iterdir():
            if not policy_child_dir.is_dir():
                continue

            policy_file = policy_child_dir / "policy.json"
            if policy_file.exists():
                task = translation_tasks.translate_policy_json_task.s(
                    str(policy_file),
                    target_language,
                    self.content_provider_name,
                    self.content_model,
                    self.content_glossary,
                )
                self.tasks.append(("policy", str(policy_file), task))
                logger.info("Added policy.json task for: %s", policy_file)

    def _add_info_updates_task(
        self, course_dir: Path, source_language: str, target_language: str
    ) -> None:
        """
        Add Celery task for translating info/updates.items.json content.

        Args:
            course_dir: Path to the course directory
            source_language: Source language code
            target_language: Target language code
        """
        updates_relative_path = getattr(
            settings,
            "COURSE_TRANSLATIONS_UPDATES_ITEMS_JSON_RELATIVE_PATH",
            "info/updates.items.json",
        )
        updates_file_path = (
            course_dir / "course" / Path(updates_relative_path).as_posix().lstrip("/")
        )

        if not updates_file_path.exists() or not updates_file_path.is_file():
            return

        task = translation_tasks.translate_info_updates_task.s(
            str(updates_file_path),
            source_language,
            target_language,
            self.content_provider_name,
            self.content_model,
            self.content_glossary,
            self.translation_validation_provider_name,
            self.translation_validation_model,
        )
        self.tasks.append(("updates", str(updates_file_path), task))
        logger.info("Added updates.items.json task for: %s", updates_file_path)

    def _render_progress(self, *, header: str, done: int, total: int) -> None:
        """Render a single-line progress message."""
        self.stdout.write(
            f"\rProgress ({header}): {done}/{total} tasks completed\n",
            ending="",
        )
        self.stdout.flush()

    def _coerce_task_outcome(self, task_result: object) -> tuple[str, str]:
        """
        Normalize a task result into (outcome, detail).

        outcome: "success" | "skipped" | "failed"
        detail: reason/error string (may be empty for success)
        """
        if isinstance(task_result, dict):
            status = task_result.get("status", TaskStatus.UNKNOWN)
            if status == TaskStatus.SUCCESS:
                return TaskStatus.SUCCESS, ""
            if status == TaskStatus.SKIPPED:
                return TaskStatus.SKIPPED, str(
                    task_result.get("reason", TaskStatus.SKIPPED)
                )
            return TaskStatus.FAILED, str(
                task_result.get("error", f"Unknown status: {status}")
            )
        return TaskStatus.FAILED, str(task_result) if task_result else "Task failed"

    def _await_group_result(
        self,
        *,
        result,
        header: str,
        already_done: int,
        total_tasks: int,
    ) -> list[object]:
        """
        Wait for a Celery group result with periodic progress reporting.
        Returns the group results list (propagate=False).
        """
        batch_completed = 0
        self.stdout.flush()

        try:
            while not result.ready():
                new_completed = sum(1 for r in result.results if r.ready())
                if new_completed > batch_completed:
                    batch_completed = new_completed
                    self._render_progress(
                        header=header,
                        done=already_done + batch_completed,
                        total=total_tasks,
                    )
                time.sleep(TASK_POLL_INTERVAL_SECONDS)

            return result.get(timeout=TASK_TIMEOUT_SECONDS, propagate=False)
        except Exception as e:
            logger.exception("Batch execution failed")
            error_msg = f"{header} batch execution timeout or error: {e}"
            raise CommandError(error_msg) from e

    def _print_batch_failure_summary(  # noqa: PLR0913
        self,
        *,
        header: str,
        batch_num: int,
        completed: int,
        skipped: int,
        failed: int,
        stats: list[str],
    ) -> None:
        self.stdout.write("\n" + "=" * 60)
        self.stdout.write(
            self.style.ERROR(f"{header} batch {batch_num} failed. Stopping execution.")
        )
        failure_summary = (
            f"Total {header} tasks processed: {completed + skipped + failed}\n"
            f"Completed: {completed}\n"
            f"Skipped: {skipped}\n"
            f"Failed: {failed}"
        )
        stats.append(failure_summary)
        self.stdout.write(failure_summary)
        self.stdout.write("=" * 60 + "\n")

    def _run_task_batches(
        self,
        tasks: list[tuple[str, str, object]],
        *,
        batch_size: int,
        header: str,
    ) -> tuple[list[str], int, int, int]:
        """
        Execute tasks as Celery groups in batches.

        Returns (stats, completed, skipped, failed).
        """
        stats: list[str] = []
        if not tasks:
            self.stdout.write(f"No tasks to execute for {header}.")
            return stats, 0, 0, 0

        total_tasks = len(tasks)
        self.stdout.write(
            f"\n{header}: executing {total_tasks} tasks in batches of {batch_size}...\n"
        )

        completed = skipped = failed = 0
        total_batches = (total_tasks + batch_size - 1) // batch_size

        for batch_index, batch_start in enumerate(
            range(0, total_tasks, batch_size), start=1
        ):
            batch_end = min(batch_start + batch_size, total_tasks)
            batch_tasks = tasks[batch_start:batch_end]

            self.stdout.write(
                f"\nProcessing {header} batch {batch_index}/{total_batches} "
                f"(tasks {batch_start + 1}-{batch_end})..."
            )

            task_signatures = [signature for _, _, signature in batch_tasks]
            metadata = [
                (task_type, file_path) for task_type, file_path, _ in batch_tasks
            ]

            result = group(task_signatures).apply_async()
            results = self._await_group_result(
                result=result,
                header=header,
                already_done=completed + skipped,
                total_tasks=total_tasks,
            )

            batch_failed = False
            for (task_type, file_path), task_result in zip(
                metadata, results, strict=False
            ):
                outcome, detail = self._coerce_task_outcome(task_result)

                if outcome == TaskStatus.SUCCESS:
                    completed += 1
                    msg = f"✓ {task_type}: {file_path}"
                    stats.append(msg)
                    self.stdout.write(self.style.SUCCESS(msg))
                elif outcome == TaskStatus.SKIPPED:
                    skipped += 1
                    msg = f"⊘ {task_type}: {file_path} - {detail}"
                    stats.append(msg)
                    self.stdout.write(self.style.WARNING(msg))
                else:
                    failed += 1
                    batch_failed = True
                    msg = f"✗ {task_type}: {file_path} - {detail}"
                    stats.append(msg)
                    self.stdout.write(self.style.ERROR(msg))

            if batch_failed:
                self._print_batch_failure_summary(
                    header=header,
                    batch_num=batch_index,
                    completed=completed,
                    skipped=skipped,
                    failed=failed,
                    stats=stats,
                )
                error_msg = f"{failed} {header} task(s) failed in batch {batch_index}"
                raise CommandError(error_msg)

        return stats, completed, skipped, failed

    def _wait_and_report_tasks(self) -> list[str]:
        """
        Run queued tasks in batches. Non-SRT tasks first, then SRT tasks.

        Fails fast if any batch contains failures.
        """
        if not self.tasks:
            self.stdout.write("No tasks to execute.")
            return []

        stats: list[str] = []

        non_srt_tasks = []
        srt_tasks = []
        for task in self.tasks:
            if task[0] == SRT_TRANSLATION_TASK_TYPE:
                srt_tasks.append(task)
            else:
                non_srt_tasks.append(task)

        non_srt_stats, non_srt_completed, non_srt_skipped, _ = self._run_task_batches(
            non_srt_tasks,
            batch_size=self.batch_size,
            header="CONTENT(TEXT/XML)",
        )
        stats.extend(non_srt_stats)

        # Mistral has rate limits and can fail if we send too many requests in parallel,
        # so we process SRT tasks one at a time for Mistral.
        # For other providers, we can use the configured batch size.
        srt_batch_size = (
            1 if self.srt_provider_name == PROVIDER_MISTRAL else self.batch_size
        )
        srt_stats, srt_completed, srt_skipped, _ = self._run_task_batches(
            srt_tasks,
            batch_size=srt_batch_size,
            header="SRT",
        )
        stats.extend(srt_stats)

        total_tasks = len(self.tasks)
        completed = non_srt_completed + srt_completed
        skipped = non_srt_skipped + srt_skipped

        self.stdout.write("\n" + "=" * 60)
        summary = f"Total tasks: {total_tasks}\nCompleted: {completed}"
        stats.append(summary)
        self.stdout.write(self.style.SUCCESS(summary))
        if skipped:
            skipped_msg = f"Skipped: {skipped}"
            stats.append(skipped_msg)
            self.stdout.write(self.style.WARNING(skipped_msg))
        self.stdout.write("=" * 60 + "\n")

        return stats

    def _add_translation_log_entry(
        self, source_language, target_language, source_course_id, command_stats=None
    ) -> None:
        """
        Add a log entry for the course translation operation.

        Args:
            source_language: Source language code
            target_language: Target language code
            command_stats: List of command statistics/logs
            source_course_id: Source course id
        """
        command_stats_str = "\n".join(command_stats) if command_stats else ""
        # A kind of translation that --only skipped used no provider.
        srt_ran = self.only != ONLY_CONTENT
        content_ran = self.only != ONLY_SUBTITLES

        CourseTranslationLog.objects.create(
            source_course_id=source_course_id,
            source_course_language=source_language,
            target_course_language=target_language,
            srt_provider_name=self.srt_provider_name if srt_ran else "",
            srt_provider_model=(self.srt_model or "") if srt_ran else "",
            content_provider_name=self.content_provider_name if content_ran else "",
            content_provider_model=(self.content_model or "") if content_ran else "",
            command_stats=command_stats_str,
        )

    def _write_translations_meta_file(  # noqa: PLR0913
        self,
        *,
        course_dir: Path,
        source_language: str,
        target_language: str,
        command_stats: list[str] | None,
        command_options: dict | None = None,
        source_course_id: CourseLocator,
    ) -> None:
        """
        Write a metadata file into <course_dir>/course/static/.translations_meta

        Contains:
          - source_language
          - target_language
          - command_options (resolved options, incl. defaults)
          - command_stats
          - Source course id

        Args:
            course_dir: Path to the course directory
            source_language: Source language code
            target_language: Target language code
            command_stats: List of command statistics/logs
            command_options: Dictionary of command options used
            source_course_id: Source course id
        """
        static_dir = course_dir / "course" / "static"
        static_dir.mkdir(parents=True, exist_ok=True)

        meta_path = static_dir / ".translations_meta"
        stats_text = "\n".join(command_stats) if command_stats else ""

        options_lines = []
        if command_options:
            # Stable, readable ordering
            for key in sorted(command_options.keys()):
                value = command_options.get(key)
                options_lines.append(f"{key}: {value}")
        options_text = "\n".join(options_lines)

        meta_contents = (
            f"source_course_id: {source_course_id}\n"
            f"source_language: {source_language}\n"
            f"target_language: {target_language}\n\n"
            f"Content Provider: {self.content_provider_name}\n"
            f"Content Model: {self.content_model}\n"
            f"SRT Provider: {self.srt_provider_name}\n"
            f"SRT Model: {self.srt_model}\n"
            f"Validation Provider: {self.translation_validation_provider_name}\n"
            f"Validation Model: {self.translation_validation_model}\n\n"
            "COMMAND_OPTIONS:\n"
            f"{options_text}\n\n"
            "COMMAND_STATS:\n"
            f"{stats_text}\n"
        )

        meta_path.write_text(meta_contents, encoding="utf-8")

        # Compute custom_md5 for the meta contents
        content = type("Content", (), {"data": meta_contents})()
        encoded_data = content.data.encode("utf-8")
        meta_custom_md5 = hashlib.md5(encoded_data).hexdigest()  # noqa: S324

        # Upsert into policies/assets.json
        policies_dir = course_dir / "course" / "policies"
        policies_dir.mkdir(parents=True, exist_ok=True)
        assets_path = policies_dir / "assets.json"

        assets = {}
        if assets_path.exists():
            try:
                assets = json.loads(assets_path.read_text(encoding="utf-8") or "{}")
            except Exception:
                logger.exception("Failed to parse policies/assets.json;")
                return  # Skip updating assets.json on parse failure

        asset_key = ".translations_meta"
        assets[asset_key] = {
            "contentType": "text/plain",
            "content_son": {
                "category": "asset",
                "course": source_course_id.course,
                "name": asset_key,
                "org": source_course_id.org,
                "revision": None,
                "run": source_course_id.run,
                "tag": "c4x",
            },
            "custom_md5": meta_custom_md5,
            "displayname": asset_key,
            "filename": f"asset-v1:{source_course_id}+type@asset+block@{asset_key}"
            if source_course_id
            else asset_key,
            "import_path": None,
            "locked": True,
            "thumbnail_location": None,
        }

        assets_path.write_text(
            json.dumps(assets, indent=4, sort_keys=True) + "\n", encoding="utf-8"
        )
