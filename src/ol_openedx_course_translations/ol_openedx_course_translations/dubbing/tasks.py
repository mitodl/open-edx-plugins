"""
Celery tasks for dubbing.

``dub_video_task`` speaks the transcript, builds the dubbed audio track and
submits a MediaConvert job; ``poll_dub_job`` re-queues itself until the job
ends, then publishes the dub to VAL. Course-level tasks let admin actions hand
the work to a CMS worker instead of doing it in a web request.
"""

import hashlib
import json
import logging
import shutil
import tempfile
from datetime import timedelta
from http import HTTPStatus
from pathlib import Path

from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)
from botocore.exceptions import ConnectionError as BotoConnectionError
from celery import shared_task
from django.db import DatabaseError, OperationalError, transaction
from django.db.models import Q
from django.utils import timezone
from opaque_keys.edx.keys import CourseKey
from requests import RequestException

from ol_openedx_course_translations.dubbing import audio, aws, ovs, timing, tts
from ol_openedx_course_translations.dubbing.api import (
    DubbingError,
    get_transcript,
    publish_dub_to_val,
    queue_course_dubs,
    queue_dub,
    storage_folder,
    swap_course,
    transcript_sha256,
    undo_course_swap,
)
from ol_openedx_course_translations.dubbing.conf import (
    config_error,
    dubbing_settings,
    openrouter_api_key,
)
from ol_openedx_course_translations.models import DubbedVideo

logger = logging.getLogger(__name__)

DUB_TASK_LIMITS = {"soft_time_limit": 55 * 60, "time_limit": 60 * 60}
# Acked only when done, and redelivered if its worker dies mid-dub, so _claim's
# heartbeat takeover can recover a dub left speaking. The 60-minute limit stays
# under the broker's 4-hour visibility timeout, so a live task is never redelivered.
DUB_TASK_DELIVERY = {"acks_late": True, "reject_on_worker_lost": True}
AUDIO_FILENAME = "audio.wav"
# A job still unfinished after this many polls is treated as failed.
MAX_POLLS = 24 * 60
# A speaking dub's row is touched after every new TTS clip; a redelivered task
# only takes over a dub that has been silent this long (its worker is gone).
HEARTBEAT_STALE = timedelta(minutes=15)
# Log TTS progress every this many sentences.
SPEAK_LOG_EVERY = 25
THROTTLING_CODES = {"ThrottlingException", "TooManyRequestsException"}
NETWORK_ERRORS = (
    BotoConnectionError,  # also SSLError and ProxyConnectionError
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)


def _work_dir(dub: DubbedVideo) -> Path:
    # Local disk, not COURSE_TRANSLATIONS_BASE_DIR: that is shared EFS in
    # production, and the worker's ephemeral-storage limit covers /tmp.
    return Path(tempfile.gettempdir()) / "dubbing" / dub.dubbed_edx_video_id


def _heartbeat(dub: DubbedVideo) -> None:
    DubbedVideo.objects.filter(pk=dub.pk).update(updated_at=timezone.now())


def _fail(dub: DubbedVideo, error: str) -> None:
    logger.error("Dub %s failed: %s", dub, error)
    dub.status = DubbedVideo.Status.FAILED
    dub.error = error[:5000]
    dub.save(update_fields=["status", "error", "updated_at"])


def _speak_all(
    texts: list[str], voice: str, dub: DubbedVideo, conf: dict
) -> list[bytes]:
    """TTS each sentence in one voice, caching clips so a retry does not pay twice."""
    clips_dir = _work_dir(dub) / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    model = conf["tts_model"]
    pcms = []
    for index, text in enumerate(texts, start=1):
        if index % SPEAK_LOG_EVERY == 0:
            logger.info("Dub %s: speaking sentence %d/%d", dub, index, len(texts))
        if not text:
            # A cue holding only a speaker label: nothing to say.
            pcms.append(b"")
            continue
        options = conf["tts_provider_options"].get(dub.language)
        # sort_keys: the same options always give the same key.
        options_key = json.dumps(options, sort_keys=True)
        key = hashlib.sha256(
            f"{model}|{voice}|{options_key}|{text}".encode()
        ).hexdigest()[:20]
        path = clips_dir / f"{key}.mp3"
        if path.exists():
            pcms.append(audio.decode(path.read_bytes()))
            continue
        mp3 = tts.speak(
            text,
            api_key=openrouter_api_key(),
            model=model,
            voice=voice,
            provider_options=options,
        )
        pcms.append(audio.decode(mp3))
        # Cached only once it decodes, so a bad clip is never reused.
        # Written whole, then renamed, so a kill mid-write leaves no partial clip.
        partial = path.with_suffix(".part")
        partial.write_bytes(mp3)
        partial.replace(path)
        _heartbeat(dub)
    return pcms


def _speak_sentences(texts: list[str], dub: DubbedVideo, conf: dict) -> list[bytes]:
    """
    Speak every sentence in one voice.

    If the main voice is gone, the whole video is spoken again with the
    fallback voice, so a video never mixes two voices.
    """
    voice = conf["voices"][dub.language]
    fallback = conf["fallback_voices"].get(dub.language)
    try:
        pcms = _speak_all(texts, voice, dub, conf)
    except tts.VoiceNotFoundError:
        if not fallback:
            raise
        logger.warning("Voice %s gone; dubbing %s with %s", voice, dub, fallback)
        voice = fallback
        pcms = _speak_all(texts, voice, dub, conf)
    dub.tts_model = conf["tts_model"]
    dub.voice = voice
    return pcms


def _resolve_source(source_video_id: str) -> tuple[str, str]:
    """Return the MediaConvert input: the OVS original, else desktop_mp4."""
    from edxval.api import get_urls_for_profiles  # noqa: PLC0415

    urls = get_urls_for_profiles(source_video_id, ["hls", "desktop_mp4"])
    original = ovs.find_original_url([urls.get("hls"), urls.get("desktop_mp4")])
    if original:
        logger.info("Dubbing %s from its OVS original", source_video_id)
        return original, DubbedVideo.SourceKind.OVS_ORIGINAL
    if (urls.get("desktop_mp4") or "").startswith("https://"):
        # No OVS original found: either the video has none, or OVS's file layout
        # or public CloudFront access changed. Say so; the dub is only 720p.
        logger.warning(
            "No OVS original found for %s; dubbing its 720p desktop_mp4 URL",
            source_video_id,
        )
        return urls["desktop_mp4"], DubbedVideo.SourceKind.DESKTOP_MP4
    msg = f"No OVS original or desktop_mp4 URL for {source_video_id}"
    raise DubbingError(msg)


def _build_track(dub: DubbedVideo, pcms, plan, duration: float, path: Path) -> float:
    """Write the dubbed audio track; return how far speech runs past the video."""
    overrun = audio.build_track(
        (  # a generator: one stretched clip in memory at a time
            (start, audio.stretch(pcm, speed))
            for pcm, (start, speed) in zip(pcms, plan.placements, strict=True)
        ),
        duration,
        path,
    )
    logger.info(
        "Dub %s: built the audio track (max speed %.2f, overrun %.1f s)",
        dub,
        plan.metrics.get("max_speed") or 0,
        overrun,
    )
    _heartbeat(dub)
    return overrun


# A replaced dub version stays this long for viewers mid-playback and caches.
OLD_VERSION_GRACE = timedelta(days=1)
POLL_DB_RETRIES = 10
# An auto-swap waits this many polls without any of the run's dubs finishing
# (two days at the default poll_seconds), then swaps whatever is ready.
SWAP_WATCH_MAX_POLLS = 2 * MAX_POLLS

# Speech may end this far past the video before it counts as cut off.
OVERRUN_TOLERANCE_S = 0.25
# When the speech does not fit the video, allow up to this speed-up.
HARD_MAX_SPEED = 1.6


def _sentences(transcript: bytes, video_s: float) -> tuple[list, list[str]]:
    """Group the transcript's cues (kept within the video) and their spoken text."""
    cues = timing.clamp_cues(timing.cues_from_transcript(transcript), video_s)
    groups = timing.group_sentences(cues)
    return groups, [timing.spoken_text([c.text for c in group]) for group in groups]


def _fit_plan(
    groups: list, durations: list[float], video_s: float, conf: dict
) -> timing.DubPlan:
    """
    Plan the dub so the speech ends with the video.

    The configured max speed is raised in steps up to HARD_MAX_SPEED; if the
    speech still runs past the end, the dub fails rather than cutting off the
    end of the lecture.
    """
    max_speed = conf["max_speed"]
    while True:
        plan = timing.plan_dub(
            groups, durations, min_speed=conf["min_speed"], max_speed=max_speed
        )
        overrun = plan.metrics["speech_end_s"] - video_s
        if overrun <= OVERRUN_TOLERANCE_S:
            return plan
        if max_speed >= HARD_MAX_SPEED:
            msg = (
                f"Speech runs {overrun:.1f}s past the end of the video even at "
                f"{HARD_MAX_SPEED}x"
            )
            raise DubbingError(msg)
        max_speed = min(round(max_speed + 0.1, 2), HARD_MAX_SPEED)


def _claim(task, dubbed_video_id: int, *, takeover: bool) -> bool:
    """
    Atomically move a dub to speaking; return whether this run got it.

    A message redelivered after its worker died (acks_late) may take over a
    speaking dub, but only one whose heartbeat has stopped: Celery also
    redelivers on a broker reconnect while the first run is still alive. If
    the heartbeat is still fresh (requeued at once by REJECT_ON_WORKER_LOST),
    the task retries once it could have gone stale.
    """
    now = timezone.now()
    claim = Q(status=DubbedVideo.Status.PENDING)
    redelivered = bool((task.request.delivery_info or {}).get("redelivered"))
    if redelivered or takeover:
        claim |= Q(
            status=DubbedVideo.Status.SPEAKING, updated_at__lt=now - HEARTBEAT_STALE
        )
    if DubbedVideo.objects.filter(claim, pk=dubbed_video_id).update(
        status=DubbedVideo.Status.SPEAKING, updated_at=now
    ):
        return True
    if (redelivered or takeover) and DubbedVideo.objects.filter(
        pk=dubbed_video_id, status=DubbedVideo.Status.SPEAKING
    ).exists():
        raise task.retry(
            kwargs={"takeover": True},
            countdown=HEARTBEAT_STALE.total_seconds(),
        )
    return False


@shared_task(bind=True, name="dub_video_task", **DUB_TASK_LIMITS, **DUB_TASK_DELIVERY)
def dub_video_task(self, dubbed_video_id: int, takeover: bool = False) -> None:  # noqa: FBT001, FBT002
    """Speak a video's transcript, build its track and submit a MediaConvert job."""
    from edxval.api import get_video_info  # noqa: PLC0415

    if not _claim(self, dubbed_video_id, takeover=takeover):
        logger.info("Dub %s is not pending; skipping", dubbed_video_id)
        return
    dub = DubbedVideo.objects.get(pk=dubbed_video_id)
    if error := config_error():
        _fail(dub, error)
        return
    conf = dubbing_settings()
    bucket = conf["storage_bucket"]
    version = dub.version + 1
    folder = storage_folder(dub, version)
    track_path = _work_dir(dub) / AUDIO_FILENAME
    job_id, fields = None, {}
    try:
        transcript = get_transcript(dub.source_edx_video_id, dub.language)
        if transcript is None:
            _fail(dub, f"No {dub.language} transcript on the source video")
            return
        duration = float(get_video_info(dub.source_edx_video_id)["duration"] or 0)
        if duration <= 0:
            _fail(dub, "Source video has no duration in VAL")
            return
        groups, texts = _sentences(transcript, duration)
        if not any(texts):
            # No cues, or only sound tags and labels: a dub would replace the
            # video's audio with silence.
            _fail(dub, "The transcript has nothing to speak")
            return
        logger.info(
            "Dub %s: %d sentences, %.0f s of video, version %d",
            dub,
            len(texts),
            duration,
            version,
        )
        # Before TTS: a source problem must fail the dub before it costs money.
        input_uri, source_kind = _resolve_source(dub.source_edx_video_id)
        pcms = _speak_sentences(texts, dub, conf)
        plan = _fit_plan(groups, [audio.seconds(p) for p in pcms], duration, conf)
        overrun = _build_track(dub, pcms, plan, duration, track_path)
        aws.s3_client().upload_file(
            str(track_path), bucket, f"{folder}/{AUDIO_FILENAME}"
        )
        track_path.unlink(missing_ok=True)
        # Claim the version before the job exists: if this run dies after
        # create_job, a later run uses a new version (and folder) instead of
        # sharing this one with an orphaned job.
        DubbedVideo.objects.filter(pk=dub.pk).update(version=version)
        # Built before the job is paid for; written with the job id after.
        fields = {
            "version": version,
            "tts_model": dub.tts_model,
            "voice": dub.voice,
            "source_kind": source_kind,
            "srt_sha256": transcript_sha256(transcript),
            "characters": sum(len(t) for t in texts),
            "metrics": {**plan.metrics, "overrun_s": round(overrun, 2)},
            "dubbed_transcript": timing.render_srt(plan.cues),
        }
        job_id = aws.submit_job(
            aws.mediaconvert_client(conf["mediaconvert_region"]),
            queue_arn=conf["mediaconvert_queue_arn"],
            role_arn=conf["mediaconvert_role_arn"],
            settings=aws.job_settings(
                input_uri,
                f"s3://{bucket}/{folder}/{AUDIO_FILENAME}",
                f"s3://{bucket}/{folder}/",
            ),
            metadata={"dubbed_video": dub.pk, "version": version},
            request_token=f"dub-{dub.dubbed_edx_video_id}-{version}",
        )
        _record_job(dub, fields, job_id)
        logger.info("Dub %s: submitted MediaConvert job %s", dub, job_id)
        # The clips only spare a retry's TTS; past this point none is needed.
        shutil.rmtree(_work_dir(dub), ignore_errors=True)
    except Exception as error:  # noqa: BLE001
        _handle_dub_error(
            dub, error, (job_id, fields), track_path, f"{folder}/{AUDIO_FILENAME}"
        )
        return
    _queue_poll(dub, 1, conf)


def _record_job(dub: DubbedVideo, fields: dict, job_id: str) -> None:
    """Save the dub's results with its running job, ready for polling."""
    for name, value in fields.items():
        setattr(dub, name, value)
    dub.mediaconvert_job_id = job_id
    dub.status = DubbedVideo.Status.TRANSCODING
    # Named fields only: a full save would undo a concurrent redub_after_job.
    dub.save(update_fields=[*fields, "mediaconvert_job_id", "status", "updated_at"])


def _handle_dub_error(
    dub: DubbedVideo, error: Exception, job, track_path: Path, track_key: str
) -> None:
    """Fail the dub, unless its job was already submitted: then poll that."""
    conf = dubbing_settings()
    job_id, fields = job
    if job_id:
        # The job is running and reads the uploaded track: keep both, and
        # retry saving the results (transcript, hash, ...) with the job id,
        # so publishing has what it needs.
        logger.exception("Dub %s: saving after submitting %s failed", dub, job_id)
        _record_job(dub, fields, job_id)
        _queue_poll(dub, 1, conf)
        return
    # Any failure fails the whole video; the course keeps the source video.
    logger.exception("Dub %s failed", dub)
    track_path.unlink(missing_ok=True)
    _fail(dub, f"{type(error).__name__}: {error}")
    # Best effort: drop the track this run may have uploaded.
    try:
        aws.s3_client().delete_object(Bucket=conf["storage_bucket"], Key=track_key)
    except Exception:
        logger.exception("Could not delete the uploaded track of %s", dub)


def _queue_poll(dub: DubbedVideo, attempt: int, conf: dict) -> None:
    """Queue the next poll; on a broker error, say so on the dub."""
    try:
        poll_dub_job.apply_async(
            args=[dub.pk, attempt],
            queue=conf["poll_queue"],
            countdown=conf["poll_seconds"],
        )
    except Exception:
        # The job keeps running; "Re-dub" (or --force) resumes polling.
        logger.exception("Could not queue the next poll for %s", dub)
        DubbedVideo.objects.filter(pk=dub.pk).update(
            error="Could not queue the next poll; use Re-dub to resume"
        )


def _fail_version(
    dub: DubbedVideo, error: str, s3, bucket: str, *, keep_files: bool = False
) -> None:
    """
    Fail a dub and delete its in-progress version's files.

    Unless a parallel poll chain has meanwhile published that version: then
    the files are live and the dub is fine, so nothing is touched.
    """
    # The row lock serializes this with publish_dub_to_val, so a version is
    # either published or failed (and deleted), never both.
    with transaction.atomic():
        locked = DubbedVideo.objects.select_for_update().get(pk=dub.pk)
        if (
            locked.status != DubbedVideo.Status.TRANSCODING
            or locked.live_version == dub.version
            or locked.version != dub.version
        ):
            # Published meanwhile, already failed and re-queued, or a newer
            # re-dub owns the row now.
            logger.warning("Dub %s moved on; ignoring: %s", dub, error)
            return
        locked.status = DubbedVideo.Status.FAILED
        locked.error = error[:5000]
        locked.save(update_fields=["status", "error", "updated_at"])
    logger.error("Dub %s failed: %s", dub, error)
    dub.status, dub.error = DubbedVideo.Status.FAILED, error[:5000]
    if not keep_files:
        aws.delete_prefix(s3, bucket, f"{storage_folder(dub, dub.version)}/")


def _transient(error: Exception) -> bool:
    """Whether an AWS error is transient (network trouble or throttling)."""
    if not isinstance(error, ClientError):
        # Network trouble passes; missing credentials or bad parameters do not.
        return isinstance(error, NETWORK_ERRORS)
    response = error.response
    status = response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
    code = response.get("Error", {}).get("Code")
    return code in THROTTLING_CODES or status >= HTTPStatus.INTERNAL_SERVER_ERROR


def _transient_publish(error: Exception) -> bool:
    """Whether a publish error (VAL's storage writes) is worth retrying."""
    if isinstance(error, RequestException):
        return True
    return _transient(error)


def _clean_up_after_publish(dub: DubbedVideo, s3, bucket: str, old_version) -> None:
    """Delete the uploaded track; schedule deleting the replaced version."""
    folder = storage_folder(dub, dub.version)
    try:
        s3.delete_object(Bucket=bucket, Key=f"{folder}/{AUDIO_FILENAME}")
    except Exception:
        logger.exception("Could not delete the audio track of %s", dub)
    if old_version and old_version != dub.version:
        # Not deleted yet: viewers who loaded the old HLS manifest still fetch
        # its segments, and caches may serve it for a while.
        # shortcut: a Celery countdown; a worker restart re-delivers it, which
        # is harmless (delete is idempotent). Use a periodic sweep if it piles up.
        try:
            delete_dub_version.apply_async(
                args=[dub.pk, old_version],
                queue=dubbing_settings()["poll_queue"],
                countdown=OLD_VERSION_GRACE.total_seconds(),
            )
        except Exception:
            logger.exception(
                "Could not schedule deleting version %s of %s", old_version, dub
            )


@shared_task(name="delete_dub_version")
def delete_dub_version(dubbed_video_id: int, version: int) -> None:
    """Delete a replaced dub version's files once its grace period is over."""
    dub = DubbedVideo.objects.get(pk=dubbed_video_id)
    if version in (dub.live_version, dub.version):
        return  # never delete what VAL points at, or a re-dub in progress
    aws.delete_prefix(
        aws.s3_client(),
        dubbing_settings()["storage_bucket"],
        f"{storage_folder(dub, version)}/",
    )


@shared_task(bind=True, name="poll_dub_job", max_retries=POLL_DB_RETRIES)
def poll_dub_job(self, dubbed_video_id: int, attempt: int = 1) -> None:
    """Check a dub's MediaConvert job; re-queue, fail, or publish to VAL."""
    try:
        _check_job(dubbed_video_id, attempt)
    except DatabaseError as error:
        # A database blip (e.g. a failover) would otherwise end the poll chain
        # silently: retry the same attempt with a growing delay.
        if self.request.retries < self.max_retries:
            raise self.retry(
                exc=error, countdown=min(60 * 2**self.request.retries, 600)
            ) from error
        logger.exception(
            "Polling dub %s gave up after database errors", dubbed_video_id
        )
        try:
            DubbedVideo.objects.filter(pk=dubbed_video_id).update(
                error="Polling stopped after database errors; use Re-dub to resume"
            )
        except DatabaseError:
            logger.exception("Could not record the polling error")
    except Exception:
        # The job is still the source of truth; Re-dub (or --force) resumes
        # polling. Say so on the dub instead of leaving it silently stuck.
        logger.exception("Polling dub %s failed", dubbed_video_id)
        DubbedVideo.objects.filter(
            pk=dubbed_video_id, status=DubbedVideo.Status.TRANSCODING
        ).update(error="Polling failed; use Re-dub to resume")


def _check_job(dubbed_video_id: int, attempt: int) -> None:
    dub = DubbedVideo.objects.get(pk=dubbed_video_id)
    if dub.status != DubbedVideo.Status.TRANSCODING:
        return
    conf = dubbing_settings()
    bucket = conf["storage_bucket"]
    s3 = aws.s3_client()
    try:
        status, message = aws.job_status(
            aws.mediaconvert_client(conf["mediaconvert_region"]),
            dub.mediaconvert_job_id,
            conf["mediaconvert_queue_arn"],
        )
    except (BotoCoreError, ClientError) as error:
        # ListJobs takes no job id, so no error is about this job (it may
        # still be running): keep polling until MAX_POLLS, and show
        # credential or permission trouble on the dub.
        logger.warning("Could not read MediaConvert jobs for %s: %s", dub, error)
        if not _transient(error):
            DubbedVideo.objects.filter(
                pk=dub.pk, status=DubbedVideo.Status.TRANSCODING
            ).update(error=f"Polling: {error}")
        status, message = "UNKNOWN", str(error)
    outputs = None
    if status == "UNKNOWN":
        outputs = aws.outputs_exist(s3, bucket, storage_folder(dub, dub.version))
        if outputs:
            # The job can't be read (out of ListJobs' view, or MediaConvert or
            # IAM trouble), but it wrote both outputs: it finished.
            status = aws.FINISHED_OK
    if status == "UNKNOWN" and outputs is None and attempt >= MAX_POLLS:
        # Job status unknown (unreadable or out of ListJobs' view) and S3
        # can't tell: give up, but keep the files, which may hold a finished job.
        _fail_version(
            dub, f"Could not check the job: {message}", s3, bucket, keep_files=True
        )
        return
    if status in aws.FINISHED_FAILED or (
        status != aws.FINISHED_OK and attempt >= MAX_POLLS
    ):
        # shortcut: a job given up on is not cancelled (edxapp cannot be scoped
        # to cancel only its own jobs in the shared account); after 24 hours of
        # polling a late finish is unlikely, and its files would only be orphaned.
        _fail_version(
            dub,
            f"MediaConvert job {status}: {message or 'gave up polling'}",
            s3,
            bucket,
        )
        return
    if status != aws.FINISHED_OK:
        logger.info("Dub %s: MediaConvert job is %s (poll %d)", dub, status, attempt)
        _queue_poll(dub, attempt + 1, conf)
        return
    _publish(dub, s3, bucket, attempt, conf)


def _publish(dub: DubbedVideo, s3, bucket: str, attempt: int, conf: dict) -> None:
    """Publish a finished job to VAL and clean up; fail or re-poll on errors."""
    old_version = dub.live_version
    try:
        published = publish_dub_to_val(dub)
    except (OperationalError, BotoCoreError, ClientError, RequestException) as error:
        if attempt < MAX_POLLS and (
            isinstance(error, OperationalError) or _transient_publish(error)
        ):
            # Transient (lock wait, failover, storage blip): keep the paid
            # output and poll again; the job is complete, so a poll publishes.
            logger.exception("Publishing dub %s hit a transient error; retrying", dub)
            _queue_poll(dub, attempt + 1, conf)
            return
        logger.exception("Publishing dub %s to VAL failed", dub)
        _fail_version(dub, f"VAL: {type(error).__name__}: {error}", s3, bucket)
        return
    except Exception as error:
        logger.exception("Publishing dub %s to VAL failed", dub)
        # VAL rolled back, so this version's files are unused; a re-dub
        # writes version + 1.
        _fail_version(dub, f"VAL: {type(error).__name__}: {error}", s3, bucket)
        return
    if not published:
        # Another poll chain published or failed this version meanwhile, or a
        # newer re-dub owns the row; nothing to do.
        return
    _clean_up_after_publish(dub, s3, bucket, old_version)
    logger.info("Dub %s is ready (version %s)", dub, dub.version)
    _redub_if_requested(dub)


def _redub_if_requested(dub: DubbedVideo) -> None:
    """Re-dub when a forced re-dub arrived mid-job and the transcript changed."""
    dub.refresh_from_db()
    if not dub.redub_after_job:
        return
    try:
        transcript = get_transcript(dub.source_edx_video_id, dub.language)
        if transcript and transcript_sha256(transcript) != dub.srt_sha256:
            queue_dub(dub)  # also clears the flag
            logger.info("Re-dubbing %s: its transcript changed mid-job", dub)
            return
        DubbedVideo.objects.filter(pk=dub.pk).update(redub_after_job=False)
    except Exception:
        logger.exception("Could not re-dub %s after its job; re-dub it by hand", dub)
        # Don't leave the run's auto-swap waiting on a re-dub that never comes.
        DubbedVideo.objects.filter(pk=dub.pk).update(redub_after_job=False)


@shared_task(name="dub_course_videos_task")
def dub_course_videos_task(course_id: str, force: bool = False) -> dict:  # noqa: FBT001, FBT002
    """Queue dubs for a course run, and its swap (admin action entry point)."""
    counts = queue_course_dubs(CourseKey.from_string(course_id), force=force)
    logger.info("Dubbing %s: %s", course_id, dict(counts))
    return dict(counts)


def queue_swap_watch(args: list, countdown: int = 0) -> None:
    """Queue a swap_when_dubbed check; on a broker error, say what to do."""
    try:
        swap_when_dubbed.apply_async(
            args=args,
            queue=dubbing_settings()["poll_queue"],
            countdown=countdown,
        )
    except Exception:
        # The dubs carry on; only the automatic swap is lost.
        logger.exception(
            "Could not queue the auto-swap of %s; run swap_dubbed_videos when "
            "its dubs finish",
            args[0],
        )


@shared_task(name="swap_when_dubbed")
def swap_when_dubbed(
    course_id: str,
    language: str,
    video_ids: list[str],
    attempt: int = 1,
    waiting: int | None = None,
) -> None:
    """
    Swap a run's videos to their dubs once none of its dubs is in progress.

    Re-queues itself every ``poll_seconds`` until then, passing on how many
    dubs it is ``waiting`` for. After SWAP_WATCH_MAX_POLLS checks in which no
    dub finished, it swaps whatever is ready and logs the dubs still in
    progress. Only dubs with a live version are swapped in, so a
    first dub that failed leaves its block on the source video.
    """
    try:
        in_progress = list(
            DubbedVideo.objects.filter(
                Q(
                    status__in=(
                        DubbedVideo.Status.PENDING,
                        DubbedVideo.Status.SPEAKING,
                        DubbedVideo.Status.TRANSCODING,
                    )
                )
                # Ready, but a forced re-dub of a newer transcript follows.
                | Q(status=DubbedVideo.Status.READY, redub_after_job=True),
                language=language,
                source_edx_video_id__in=video_ids,
            ).values_list("source_edx_video_id", flat=True)
        )
    except DatabaseError:
        # A database blip (e.g. a failover) must not end the watch: check again.
        logger.exception("Auto-swap of %s could not check its dubs", course_id)
        in_progress = None
    if in_progress and waiting is not None and len(in_progress) < waiting:
        attempt = 1  # A dub finished: the run is moving, not stuck.
    if in_progress != [] and attempt < SWAP_WATCH_MAX_POLLS:
        waiting = waiting if in_progress is None else len(in_progress)
        queue_swap_watch(
            [course_id, language, video_ids, attempt + 1, waiting],
            countdown=dubbing_settings()["poll_seconds"],
        )
        return
    if in_progress != []:
        logger.error(
            "Auto-swap of %s stopped waiting for its dubs (in progress: %s); "
            "swapping the ready ones. Re-dub the stuck ones with --force, then "
            "swap again",
            course_id,
            ", ".join(in_progress[:10]) if in_progress else "could not check",
        )
    course_key = CourseKey.from_string(course_id)
    try:
        counts = swap_course(course_key, language=language, source_ids=video_ids)
        # Split can discard a bulk write that collided with a Studio save
        # (see _settle_undo_rows); a second pass re-applies what was lost.
        if counts["swapped"] and (
            lost := swap_course(course_key, language=language, source_ids=video_ids)[
                "swapped"
            ]
        ):
            logger.warning(
                "Auto-swap %s: re-applied %d swaps lost to concurrent edits",
                course_id,
                lost,
            )
    except Exception:
        # Safe to re-run: blocks already on their dub count as already_swapped.
        logger.exception("Auto-swap of %s failed; run swap_dubbed_videos", course_id)
        return
    if counts["left_unpublished"] or counts["dub_missing_in_val"]:
        # Nobody reads an automatic swap's counts; these need a person.
        logger.warning(
            "Auto-swap %s: %s. Publish the unpublished blocks, re-dub the dubs "
            "missing in VAL, then swap again",
            course_id,
            dict(counts),
        )
        return
    logger.info("Auto-swap %s: %s", course_id, dict(counts))


@shared_task(name="swap_dubbed_videos_task")
def swap_dubbed_videos_task(course_id: str, undo: bool = False) -> dict:  # noqa: FBT001, FBT002
    """Swap a course run's videos to their dubs, or undo it."""
    course_key = CourseKey.from_string(course_id)
    counts = undo_course_swap(course_key) if undo else swap_course(course_key)
    logger.info("Swap (undo=%s) %s: %s", undo, course_id, dict(counts))
    return dict(counts)
