"""Copy a course's missing video thumbnails from another edxapp's media storage."""

from functools import cached_property
from urllib.parse import quote

import boto3
import requests
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError
from edxval.models import VideoImage
from edxval.utils import get_video_image_storage

REQUEST_TIMEOUT_SECONDS = 30


class Command(BaseCommand):
    """Copy a course's missing video thumbnails under their existing keys."""

    help = __doc__

    def add_arguments(self, parser):
        """Add the course key and the source media location."""
        parser.add_argument("course_key", help="Course key on this instance.")
        parser.add_argument(
            "source_base_url",
            help=(
                "Public URL, e.g. "
                "https://xpro-production-edxapp-storage.s3.amazonaws.com/media/, or "
                "s3://xpro-production-edxapp-storage/media/ to read with this "
                "instance's AWS credentials."
            ),
        )

    @cached_property
    def s3_client(self):
        """S3 client using this instance's own AWS credentials."""
        return boto3.client("s3")

    def handle(self, course_key, source_base_url, **options):  # noqa: ARG002
        """Copy each thumbnail key that is missing from local storage."""
        storage = get_video_image_storage()
        names = VideoImage.objects.filter(
            course_video__course_id=course_key
        ).values_list("image", flat=True)
        keys = sorted({name for name in names if name})
        if not keys:
            self.stderr.write(f"No video thumbnails found for {course_key}")
        missing = 0
        for key in keys:
            try:
                copied = self.copy_thumbnail(storage, key, source_base_url)
            except Exception as exc:  # noqa: BLE001
                # Keep going: a key that always fails (e.g. one storage rejects)
                # would otherwise block every key after it on each re-run.
                self.stderr.write(f"missing {key}: {exc!r}")
                copied = False
            if not copied:
                missing += 1
        if missing:
            msg = f"{missing} of {len(keys)} thumbnails could not be copied"
            raise CommandError(msg)

    def copy_thumbnail(self, storage, key, source_base_url):
        """Download one thumbnail and save it under the same key, unless present.

        Return whether the key is now in local storage.
        """
        if storage.exists(key):
            self.stdout.write(f"skipped {key}")
            return True
        if source_base_url.startswith("s3://"):
            return self.copy_from_s3(storage, key, source_base_url)
        url = f"{source_base_url.rstrip('/')}/{quote(key)}"
        response = requests.get(url, timeout=REQUEST_TIMEOUT_SECONDS)
        content_type = response.headers.get("Content-Type", "")
        # A non-image 200 usually means a wrong base URL; saving it would stick.
        if response.ok and content_type.startswith("image/"):
            storage.save(key, ContentFile(response.content))
            self.stdout.write(f"copied {key}")
            return True
        self.stderr.write(f"missing {key}: HTTP {response.status_code} {content_type}")
        return False

    def copy_from_s3(self, storage, key, source_base_url):
        """Copy one thumbnail from an ``s3://bucket/prefix/`` source.

        A failed read raises, and ``handle`` reports the key as missing.
        """
        bucket, _, prefix = source_base_url.removeprefix("s3://").partition("/")
        prefix = prefix.strip("/")
        source_key = f"{prefix}/{key}" if prefix else key
        source = self.s3_client.get_object(Bucket=bucket, Key=source_key)
        content_type = source.get("ContentType", "")
        if not content_type.startswith("image/"):
            self.stderr.write(f"missing {key}: {content_type}")
            return False
        storage.save(key, ContentFile(source["Body"].read()))
        self.stdout.write(f"copied {key}")
        return True
