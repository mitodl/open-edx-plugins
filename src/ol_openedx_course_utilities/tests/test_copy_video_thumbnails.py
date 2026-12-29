"""Tests for the copy_video_thumbnails management command."""

from io import BytesIO, StringIO

import boto3
import pytest
import responses
from botocore.response import StreamingBody
from botocore.stub import Stubber
from django.core.exceptions import SuspiciousFileOperation
from django.core.files.base import ContentFile
from django.core.files.storage import InMemoryStorage
from django.core.management import CommandError, call_command
from edxval.models import CourseVideo, Video, VideoImage

COMMAND = "copy_video_thumbnails"
COURSE_ID = "course-v1:OL+T1+R1"
BASE = "https://source-edxapp-storage.s3.amazonaws.com/media/"
S3_SOURCE = "s3://source-edxapp-storage/media/"
PNG = b"\x89PNG\r\n\x1a\n"


@pytest.fixture
def storage(mocker):
    """Swap edx-val's image storage for an in-memory one."""
    in_memory = InMemoryStorage()
    mocker.patch(
        "ol_openedx_course_utilities.management.commands."
        "copy_video_thumbnails.get_video_image_storage",
        return_value=in_memory,
    )
    return in_memory


def make_image(edx_video_id, name):
    """Create the edx-val rows a course import leaves behind for one video."""
    video = Video.objects.create(edx_video_id=edx_video_id, status="upload", duration=0)
    course_video = CourseVideo.objects.create(video=video, course_id=COURSE_ID)
    VideoImage.create_or_update(course_video, file_name=name)


@pytest.fixture
def s3(mocker):
    """Stub the S3 client, checking the parameters of every call."""
    client = boto3.client(
        "s3",
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",  # noqa: S106  # pragma: allowlist secret
    )
    mocker.patch.object(boto3, "client", return_value=client)
    with Stubber(client) as stubber:
        yield stubber
        stubber.assert_no_pending_responses()


def add_s3_object(s3, key, content_type="image/png"):
    """Expect one read of ``key`` from the source bucket."""
    s3.add_response(
        "get_object",
        {"Body": StreamingBody(BytesIO(PNG), len(PNG)), "ContentType": content_type},
        {"Bucket": "source-edxapp-storage", "Key": key},
    )


def run_command(missing=0, source=BASE):
    """Run the command and return its stdout and stderr.

    With ``missing``, expect it to end in a CommandError naming that many keys.
    """
    out, err = StringIO(), StringIO()
    if missing:
        with pytest.raises(CommandError, match=rf"^{missing} of \d+ thumbnails"):
            call_command(COMMAND, COURSE_ID, source, stdout=out, stderr=err)
    else:
        call_command(COMMAND, COURSE_ID, source, stdout=out, stderr=err)
    return out.getvalue(), err.getvalue()


@pytest.mark.django_db
@responses.activate
def test_copies_missing_thumbnail_under_same_key(storage):
    """A missing thumbnail is downloaded and saved under its key.

    The "#" is part of the object name, so it must be URL-encoded.
    """
    make_image("vid-1", "video-images/frame#1.png")
    responses.get(
        BASE + "video-images/frame%231.png", body=PNG, content_type="image/png"
    )

    out, _ = run_command()

    assert storage.open("video-images/frame#1.png").read() == PNG
    assert "copied video-images/frame#1.png" in out


@pytest.mark.django_db
@responses.activate
def test_skips_existing_without_request(storage):
    """A thumbnail already in local storage is left alone and not fetched."""
    make_image("vid-1", "video-images/a.png")
    storage.save("video-images/a.png", ContentFile(b"LOCAL"))

    out, _ = run_command()

    assert len(responses.calls) == 0
    assert storage.open("video-images/a.png").read() == b"LOCAL"
    assert "skipped video-images/a.png" in out


@pytest.mark.django_db
@responses.activate
@pytest.mark.parametrize(
    "source",
    [
        pytest.param({"status": 404}, id="not-found"),
        # A 200 that isn't an image usually means a wrong base URL.
        pytest.param(
            {"body": "<html></html>", "content_type": "text/html"}, id="not-an-image"
        ),
    ],
)
def test_failed_or_non_image_response_is_not_saved(storage, source):
    """Nothing is saved, so a later run with the right URL still copies it.

    The command still fails, so a missing thumbnail isn't mistaken for success.
    """
    make_image("vid-1", "video-images/a.png")
    responses.get(BASE + "video-images/a.png", **source)

    _, err = run_command(missing=1)

    assert not storage.exists("video-images/a.png")
    assert "missing video-images/a.png" in err


@pytest.mark.django_db
@responses.activate
def test_error_on_one_key_does_not_stop_the_rest(storage, mocker):
    """A key that always fails (e.g. a traversal key from OLX) is skipped over."""
    make_image("vid-1", "video-images/../../x.png")
    make_image("vid-2", "video-images/ok.png")
    responses.get(BASE + "video-images/ok.png", body=PNG, content_type="image/png")
    real_exists = storage.exists

    def exists(name):
        if ".." in name:
            raise SuspiciousFileOperation(name)
        return real_exists(name)

    mocker.patch.object(storage, "exists", side_effect=exists)

    out, err = run_command(missing=1)

    assert "missing video-images/../../x.png" in err
    assert "copied video-images/ok.png" in out
    assert storage.exists("video-images/ok.png")


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("source", "source_key"),
    [
        (S3_SOURCE, "media/video-images/frame#1.png"),
        ("s3://source-edxapp-storage/media", "media/video-images/frame#1.png"),
        ("s3://source-edxapp-storage", "video-images/frame#1.png"),
    ],
)
def test_copies_from_s3(storage, s3, source, source_key):
    """An s3:// source is read by object key, which is not URL-encoded."""
    make_image("vid-1", "video-images/frame#1.png")
    add_s3_object(s3, source_key)

    out, _ = run_command(source=source)

    assert storage.open("video-images/frame#1.png").read() == PNG
    assert "copied video-images/frame#1.png" in out


@pytest.mark.django_db
def test_s3_failures_are_reported_and_do_not_stop_the_rest(storage, s3):
    """Unreadable and non-image objects aren't saved; later keys still copy."""
    make_image("vid-1", "video-images/a-denied.png")
    make_image("vid-2", "video-images/b-html.png")
    make_image("vid-3", "video-images/c-ok.png")
    s3.add_client_error("get_object", "AccessDenied", http_status_code=403)
    add_s3_object(s3, "media/video-images/b-html.png", content_type="text/html")
    add_s3_object(s3, "media/video-images/c-ok.png")

    out, err = run_command(missing=2, source=S3_SOURCE)

    assert "missing video-images/a-denied.png" in err
    assert "AccessDenied" in err
    assert "missing video-images/b-html.png: text/html" in err
    assert "copied video-images/c-ok.png" in out
    assert not storage.exists("video-images/a-denied.png")
    assert not storage.exists("video-images/b-html.png")
