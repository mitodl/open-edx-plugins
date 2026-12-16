"""
S3 and MediaConvert calls for dubbing.

The job settings copy odl-video-service's ``config/mediaconvert.json`` (same
HLS ladder and 720p mp4, thumbnails dropped), with the dubbed track added as
an external audio input that replaces the video's own audio.
"""

import copy
import logging
from http import HTTPStatus
from typing import Any

import boto3
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger(__name__)

HLS_BASENAME = "video"
HLS_MANIFEST = f"{HLS_BASENAME}.m3u8"
MP4_NAME_MODIFIER = "_custom"
MP4_FILENAME = f"{HLS_BASENAME}{MP4_NAME_MODIFIER}.mp4"
PUBLIC_READ = {"AccessControl": {"CannedAcl": "PUBLIC_READ"}}

FINISHED_OK = "COMPLETE"
FINISHED_FAILED = {"ERROR", "CANCELED"}


def _h264(width: int, height: int, bitrate: int, **extra) -> dict:
    return {
        "Width": width,
        "Height": height,
        "CodecSettings": {
            "Codec": "H_264",
            "H264Settings": {
                "Bitrate": bitrate,
                "RateControlMode": "CBR",
                "InterlaceMode": "PROGRESSIVE",
                **extra,
            },
        },
    }


def _aac(bitrate: int, coding_mode: str = "CODING_MODE_2_0") -> list[dict]:
    return [
        {
            "CodecSettings": {
                "Codec": "AAC",
                "AacSettings": {
                    "Bitrate": bitrate,
                    "CodingMode": coding_mode,
                    "SampleRate": 44100,
                },
            }
        }
    ]


def _hls_output(name: str, width: int, height: int, bitrate: int, audio: int):
    return {
        "NameModifier": name,
        "ContainerSettings": {"Container": "M3U8"},
        "VideoDescription": _h264(
            width, height, bitrate, GopSize=90, GopSizeUnits="FRAMES"
        ),
        "AudioDescriptions": _aac(audio),
    }


# (NameModifier, width, height, video bitrate, audio bitrate), as in OVS.
HLS_LADDER = [
    ("_HLS2M", 1024, 576, 1872000, 128000),
    ("_HLS1.5M", 960, 540, 1500000, 128000),
    ("_HLS400k", 400, 224, 400000, 96000),
]
MP4_BITRATE = 1800000 + 96000

JOB_SETTINGS_TEMPLATE: dict[str, Any] = {
    "OutputGroups": [
        {
            "Name": "Apple HLS",
            "OutputGroupSettings": {
                "Type": "HLS_GROUP_SETTINGS",
                "HlsGroupSettings": {
                    "SegmentLength": 10,
                    "MinSegmentLength": 0,
                    "ManifestDurationFormat": "INTEGER",
                    "CodecSpecification": "RFC_4281",
                    "DirectoryStructure": "SINGLE_DIRECTORY",
                    "ManifestCompression": "NONE",
                    "CaptionLanguageSetting": "OMIT",
                    "OutputSelection": "MANIFESTS_AND_SEGMENTS",
                    "Destination": None,
                    "DestinationSettings": {"S3Settings": PUBLIC_READ},
                },
            },
            "Outputs": [_hls_output(*rung) for rung in HLS_LADDER],
        },
        {
            "Name": "File Group",
            "OutputGroupSettings": {
                "Type": "FILE_GROUP_SETTINGS",
                "FileGroupSettings": {
                    "Destination": None,
                    "DestinationSettings": {"S3Settings": PUBLIC_READ},
                },
            },
            "Outputs": [
                {
                    "NameModifier": MP4_NAME_MODIFIER,
                    "ContainerSettings": {"Container": "MP4", "Mp4Settings": {}},
                    "VideoDescription": {
                        **_h264(
                            1280,
                            720,
                            1800000,
                            FramerateControl="SPECIFIED",
                            FramerateNumerator=30,
                            FramerateDenominator=1,
                        ),
                        "ScalingBehavior": "DEFAULT",
                    },
                    "AudioDescriptions": _aac(96000, "CODING_MODE_1_0"),
                }
            ],
        },
    ],
    "Inputs": [
        {
            "AudioSelectors": {
                "Audio Selector 1": {
                    "DefaultSelection": "DEFAULT",
                    "ExternalAudioFileInput": None,
                }
            },
            "VideoSelector": {},
            "TimecodeSource": "ZEROBASED",
            "FileInput": None,
        }
    ],
}


def job_settings(input_uri: str, audio_uri: str, destination_uri: str) -> dict:
    """
    Build MediaConvert job settings.

    ``destination_uri`` is an ``s3://bucket/prefix/`` folder; outputs land in
    it as ``video.m3u8`` (plus renditions and segments) and ``video_custom.mp4``.
    """
    job: dict[str, Any] = copy.deepcopy(JOB_SETTINGS_TEMPLATE)
    job_input = job["Inputs"][0]
    job_input["FileInput"] = input_uri
    job_input["AudioSelectors"]["Audio Selector 1"]["ExternalAudioFileInput"] = (
        audio_uri
    )
    destination = destination_uri.rstrip("/") + "/" + HLS_BASENAME
    hls, mp4 = job["OutputGroups"]
    hls["OutputGroupSettings"]["HlsGroupSettings"]["Destination"] = destination
    mp4["OutputGroupSettings"]["FileGroupSettings"]["Destination"] = destination
    return job


def s3_client():
    """Return an S3 client using the worker's ambient AWS credentials."""
    return boto3.client("s3")


def mediaconvert_client(region: str):
    """Return a MediaConvert client for ``region``."""
    return boto3.client("mediaconvert", region_name=region)


def submit_job(  # noqa: PLR0913
    client,
    *,
    queue_arn: str,
    role_arn: str,
    settings: dict,
    metadata: dict,
    request_token: str,
) -> str:
    """
    Submit a MediaConvert job and return its id.

    ``request_token`` makes a quick retry of the request (by botocore) return
    the same job; AWS only honours it for about a minute.
    """
    response = client.create_job(
        Queue=queue_arn,
        Role=role_arn,
        Settings=settings,
        UserMetadata={k: str(v) for k, v in metadata.items()},
        ClientRequestToken=request_token,
    )
    return response["Job"]["Id"]


# The queue only holds this deployment's dubs. A job pushed out of the newest
# 200 (e.g. a bulk course dub) reads as UNKNOWN; its S3 outputs decide then.
LIST_JOBS_PAGE_SIZE = 20
LIST_JOBS_MAX_PAGES = 10


def job_status(client, job_id: str, queue_arn: str) -> tuple[str, str]:
    """
    Return ``(status, error message)`` of a MediaConvert job in our queue.

    Read with ListJobs scoped to the queue rather than GetJob: IAM can limit
    ListJobs to one queue, while GetJob is authorized per job and would
    expose other jobs in the shared account. Newest jobs come first, so a
    job being polled is normally on the first page; at most
    ``LIST_JOBS_MAX_PAGES`` are read per poll, and a miss reads as UNKNOWN.
    """
    paginator = client.get_paginator("list_jobs")
    # ListJobs documents a queue name; IAM still checks the queue's ARN.
    queue = queue_arn.rsplit("/", 1)[-1]
    pages = paginator.paginate(
        Queue=queue,
        Order="DESCENDING",
        PaginationConfig={
            "MaxItems": LIST_JOBS_MAX_PAGES * LIST_JOBS_PAGE_SIZE,
            "PageSize": LIST_JOBS_PAGE_SIZE,
        },
    )
    for page in pages:
        for job in page.get("Jobs", []):
            if job["Id"] == job_id:
                return job["Status"], job.get("ErrorMessage", "")
    return "UNKNOWN", f"job {job_id} not listed in the queue"


def outputs_exist(s3, bucket: str, folder: str) -> bool | None:
    """
    Whether both job outputs are in ``folder``.

    None when S3 can't tell (throttling, credentials, network): only a 404
    means an output is missing.
    """
    try:
        for name in (HLS_MANIFEST, MP4_FILENAME):
            s3.head_object(Bucket=bucket, Key=f"{folder}/{name}")
    except ClientError as error:
        status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if status == HTTPStatus.NOT_FOUND:
            return False
        logger.warning("Could not check the outputs in %s: %s", folder, error)
        return None
    except (BotoCoreError, OSError) as error:
        logger.warning("Could not check the outputs in %s: %s", folder, error)
        return None
    return True


def delete_prefix(s3, bucket: str, prefix: str) -> None:
    """Delete every object under ``prefix``."""
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        objects = [{"Key": item["Key"]} for item in page.get("Contents", [])]
        if objects:
            response = s3.delete_objects(Bucket=bucket, Delete={"Objects": objects})
            # S3 answers 200 even when single keys fail; say so.
            for error in response.get("Errors", []):
                logger.warning(
                    "Could not delete s3://%s/%s: %s",
                    bucket,
                    error.get("Key"),
                    error.get("Code"),
                )
