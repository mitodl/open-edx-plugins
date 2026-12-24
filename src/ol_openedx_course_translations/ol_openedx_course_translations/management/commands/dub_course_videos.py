"""Queue AI dubs for the videos of a translated course run."""

from django.core.management.base import BaseCommand, CommandError
from opaque_keys import InvalidKeyError
from opaque_keys.edx.keys import CourseKey

from ol_openedx_course_translations.dubbing.api import DubbingError, queue_course_dubs


class Command(BaseCommand):
    """Queue a dub for every video in a course run that needs one."""

    help = (
        "Queue AI dubs for every video in a translated course run, using the "
        "run's language transcripts. Videos whose ready dub matches the current "
        "transcript are skipped; stale dubs are reported and re-dubbed with "
        "--force. Once the run's dubs are done, its videos are swapped to them "
        "(unless --no-swap)."
    )

    def add_arguments(self, parser) -> None:
        """Add command arguments."""
        parser.add_argument("course_id", help="Translated course run key")
        parser.add_argument(
            "--language",
            help="Language to dub into (default: the course's language)",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help=(
                "Re-dub stale dubs and dubs stuck generating speech, and resume "
                "polling for transcoding ones"
            ),
        )
        parser.add_argument(
            "--no-swap",
            action="store_true",
            help=(
                "Don't swap the videos when the dubs are done, so they can be "
                "checked first; dubs already live are not re-dubbed. Swap later "
                "with swap_dubbed_videos. An auto-swap already waiting from an "
                "earlier run still happens (undo it with swap_dubbed_videos --undo)"
            ),
        )

    def handle(self, *args, **options) -> None:  # noqa: ARG002
        """Queue the dubs and print counts by outcome."""
        try:
            course_key = CourseKey.from_string(options["course_id"])
        except InvalidKeyError as error:
            msg = f"Invalid course key: {options['course_id']}"
            raise CommandError(msg) from error
        try:
            counts = queue_course_dubs(
                course_key,
                language=options["language"],
                force=options["force"],
                swap=not options["no_swap"],
            )
        except DubbingError as error:
            raise CommandError(str(error)) from error
        for outcome, count in sorted(counts.items()):
            self.stdout.write(f"{outcome}: {count}")
        if counts["live_not_redubbed"]:
            self.stdout.write(
                self.style.WARNING(
                    "Live dubs were not re-dubbed: a re-dub goes live in every run "
                    "playing it, so --no-swap leaves them. Drop --no-swap to re-dub."
                )
            )
        if counts["stale"]:
            self.stdout.write(
                self.style.WARNING("Stale dubs were not re-dubbed; use --force.")
            )
