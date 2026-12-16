"""Switch a translated course run's video blocks to their ready dubs."""

from django.core.management.base import BaseCommand, CommandError
from opaque_keys import InvalidKeyError
from opaque_keys.edx.keys import CourseKey

from ol_openedx_course_translations.dubbing.api import (
    DubbingError,
    swap_course,
    undo_course_swap,
)


class Command(BaseCommand):
    """Swap a course run's videos to their dubs, or undo the swap."""

    help = (
        "Point every video block in a course run that has a ready dub at the "
        "dub, saving the old video settings so --undo can restore them."
    )

    def add_arguments(self, parser) -> None:
        """Add command arguments."""
        parser.add_argument("course_id", help="Translated course run key")
        parser.add_argument(
            "--language",
            help="Language of the dubs (default: the course's language)",
        )
        parser.add_argument(
            "--undo", action="store_true", help="Restore the source videos"
        )
        parser.add_argument(
            "--dry-run", action="store_true", help="Report without changing anything"
        )

    def handle(self, *args, **options) -> None:  # noqa: ARG002
        """Swap or undo, and print counts by outcome."""
        try:
            course_key = CourseKey.from_string(options["course_id"])
        except InvalidKeyError as error:
            msg = f"Invalid course key: {options['course_id']}"
            raise CommandError(msg) from error
        try:
            if options["undo"]:
                counts = undo_course_swap(course_key, dry_run=options["dry_run"])
            else:
                counts = swap_course(
                    course_key,
                    language=options["language"],
                    dry_run=options["dry_run"],
                )
        except DubbingError as error:
            raise CommandError(str(error)) from error
        if options["dry_run"]:
            self.stdout.write("Dry run: nothing changed.")
        for outcome, count in sorted(counts.items()):
            self.stdout.write(f"{outcome}: {count}")
