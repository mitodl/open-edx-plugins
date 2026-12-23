"""
Open edX glue for dubbing: VAL, the modulestore, and queueing tasks.

Imports of edx-platform code are kept inside functions so the module loads
in plain unit tests, like the rest of this plugin.
"""

import hashlib
import logging
from collections import Counter
from datetime import timedelta

from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone
from opaque_keys.edx.keys import CourseKey

from ol_openedx_course_translations.dubbing.aws import (
    HLS_MANIFEST,
    MP4_BITRATE,
    MP4_FILENAME,
)
from ol_openedx_course_translations.dubbing.conf import (
    config_error,
    dubbing_settings,
)
from ol_openedx_course_translations.models import DubbedVideo, DubbedVideoSwap
from ol_openedx_course_translations.utils.course_translations import LanguageCode

logger = logging.getLogger(__name__)

VAL_STATUS = "file_complete"
YOUTUBE_FIELDS = (
    "youtube_id_0_75",
    "youtube_id_1_0",
    "youtube_id_1_25",
    "youtube_id_1_5",
)
SWAPPED_FIELDS = ("html5_sources", "transcripts", *YOUTUBE_FIELDS)
BITS_PER_KILOBIT = 1000
# Past the dub task's hard time limit, a dub still "speaking" has no worker.
STUCK_AFTER = timedelta(minutes=65)
# A swap writes its row just before the block; a row this old has no swap
# still writing it.
SWAP_IN_FLIGHT = timedelta(minutes=10)


class DubbingError(Exception):
    """A dubbing request that cannot go ahead."""


def transcript_sha256(content: bytes) -> str:
    """Hash a transcript, to spot dubs made from an older translation."""
    return hashlib.sha256(content).hexdigest()


def get_transcript(edx_video_id: str, language: str) -> bytes | None:
    """Return the VAL transcript of a video in ``language`` (BCP47), or None."""
    from edxval.api import get_video_transcript_data  # noqa: PLC0415

    data = get_video_transcript_data(edx_video_id, language)
    if not data:
        return None
    content = data["content"]
    return content.encode("utf-8") if isinstance(content, str) else content


def course_language(course_key: CourseKey, language: str | None = None) -> str:
    """Return the BCP47 language of a course run, or ``language`` if given."""
    from xmodule.modulestore.django import modulestore  # noqa: PLC0415

    if language:
        return LanguageCode(language).to_bcp47()
    course = modulestore().get_course(course_key)
    if course is None:
        msg = f"Course {course_key} not found"
        raise DubbingError(msg)
    if not course.language:
        msg = f"Course {course_key} has no language set; pass --language"
        raise DubbingError(msg)
    return LanguageCode(course.language).to_bcp47()


def _video_blocks(course_key: CourseKey) -> list:
    from xmodule.modulestore.django import modulestore  # noqa: PLC0415

    return modulestore().get_items(course_key, qualifiers={"category": "video"})


def course_source_video_ids(course_key: CourseKey) -> list[str]:
    """
    Source VAL ids of the course's video blocks, in course order.

    A block already swapped to a dub counts as its source video.
    """
    block_ids = [
        video_id
        for block in _video_blocks(course_key)
        if (video_id := (block.edx_video_id or "").strip())
    ]
    sources = dict(
        DubbedVideo.objects.filter(dubbed_edx_video_id__in=block_ids).values_list(
            "dubbed_edx_video_id", "source_edx_video_id"
        )
    )
    return list(dict.fromkeys(sources.get(v, v) for v in block_ids))


def on_commit(func) -> None:
    """
    Run ``func`` after the transaction commits.

    In a bulk admin action (one transaction), one failed send must not skip
    the sends after it; in autocommit the error reaches the caller.
    """
    robust = transaction.get_connection().in_atomic_block
    transaction.on_commit(func, robust=robust)


def queue_dub(dub: DubbedVideo) -> bool:
    """
    Mark a dub pending and queue its task after the transaction commits.

    Only if the row is unchanged since ``dub`` was read, so a dub a worker has
    just claimed is never reset to pending and dubbed twice. Returns whether
    it was queued.
    """
    from ol_openedx_course_translations.dubbing.tasks import (  # noqa: PLC0415
        dub_video_task,
    )

    queued_at = timezone.now()
    updated = DubbedVideo.objects.filter(
        pk=dub.pk, status=dub.status, updated_at=dub.updated_at
    ).update(
        status=DubbedVideo.Status.PENDING,
        error="",
        redub_after_job=False,
        updated_at=queued_at,
    )
    if not updated:
        return False
    dub.refresh_from_db()
    queue = dubbing_settings()["queue"]

    def send():
        try:
            dub_video_task.apply_async(args=[dub.pk], queue=queue)
        except Exception:
            # Not left pending with no task (an auto-swap would wait on it);
            # the live version, if any, keeps playing. Only this attempt's
            # row: a newer queueing or a worker's claim has moved updated_at.
            DubbedVideo.objects.filter(
                pk=dub.pk, status=DubbedVideo.Status.PENDING, updated_at=queued_at
            ).update(
                status=DubbedVideo.Status.FAILED,
                error="Could not queue the dub task; run the dub again",
                updated_at=timezone.now(),
            )
            raise

    on_commit(send)
    return True


def check_dubbable(course_key: CourseKey, language: str | None = None) -> str:
    """
    Return the run's BCP47 language.

    Raises DubbingError if dubbing is not configured (so nothing is queued
    only to fail on the worker) or the language has no voice.
    """
    if error := config_error():
        raise DubbingError(error)
    language = course_language(course_key, language)
    if language not in dubbing_settings()["voices"]:
        msg = f"No TTS voice configured for {language}"
        raise DubbingError(msg)
    return language


def resume_polling(dub: DubbedVideo) -> None:
    """
    Queue a poll for a transcoding dub whose poll chain may have ended.

    If the old chain is still alive, two chains poll the same job; publishing
    is idempotent, so the second one just finds the dub ready.
    """
    from ol_openedx_course_translations.dubbing.tasks import (  # noqa: PLC0415
        poll_dub_job,
    )

    queue = dubbing_settings()["poll_queue"]
    on_commit(lambda: poll_dub_job.apply_async(args=[dub.pk], queue=queue))


def requeue_stuck_or_failed(dub: DubbedVideo) -> str:
    """
    Re-queue a dub on request; return what was done.

    A transcoding dub gets a fresh poll (its MediaConvert job is still the
    source of truth). A speaking dub whose last heartbeat is newer than
    STUCK_AFTER still has a live worker and is left alone. Anything else is
    dubbed again.
    """
    if dub.status == DubbedVideo.Status.TRANSCODING:
        resume_polling(dub)
        return "resumed_polling"
    if (
        dub.status == DubbedVideo.Status.SPEAKING
        and dub.updated_at > timezone.now() - STUCK_AFTER
    ):
        return "in_progress"
    return "queued" if queue_dub(dub) else "in_progress"


def _queue_video_dub(  # noqa: PLR0911
    video_id: str, language: str, *, force: bool, swap: bool = True
) -> str:
    """Queue one video's dub if it needs one; return the outcome."""
    transcript = get_transcript(video_id, language)
    if transcript is None:
        return "no_transcript"
    dub, _ = DubbedVideo.objects.get_or_create(
        source_edx_video_id=video_id, language=language
    )
    in_progress = dub.status in (
        DubbedVideo.Status.SPEAKING,
        DubbedVideo.Status.TRANSCODING,
    )
    if in_progress and not force:
        return "in_progress"
    if dub.status == DubbedVideo.Status.READY:
        if dub.srt_sha256 == transcript_sha256(transcript):
            return "up_to_date"
        if not force:
            return "stale"
    if not swap and dub.swaps.exists():
        # A re-dub replaces the audio behind the same VAL id, so it would go
        # live in every run already playing this dub, unchecked. Undo deletes
        # a row once draft and published are restored; one kept inactive means
        # the published block (or a draft) may still play the dub.
        return "live_not_redubbed"
    # queue_dub fails the dub itself if its task can't be sent.
    outcome = requeue_stuck_or_failed(dub)
    if outcome in ("resumed_polling", "in_progress"):
        return _redub_after_running_job(dub.pk, transcript) or outcome
    return outcome


def _redub_after_running_job(dub_pk: int, transcript: bytes) -> str | None:
    """
    Ask for a re-dub once the running job publishes, or now if it just did.

    Under the row lock publishing takes, so the job cannot publish between
    the check and the flag: either the poll sees the flag after publishing,
    or this sees the dub ready and compares the transcript itself.
    """
    with transaction.atomic():
        locked = DubbedVideo.objects.select_for_update().get(pk=dub_pk)
        if locked.status in (
            DubbedVideo.Status.SPEAKING,
            DubbedVideo.Status.TRANSCODING,
        ):
            locked.redub_after_job = True
            locked.save(update_fields=["redub_after_job"])
            return None
        if (
            locked.status == DubbedVideo.Status.READY
            and locked.srt_sha256 != transcript_sha256(transcript)
            and queue_dub(locked)
        ):
            return "queued"
    return None


def queue_course_dubs(
    course_key: CourseKey,
    *,
    language: str | None = None,
    force: bool = False,
    swap: bool = True,
) -> Counter:
    """
    Queue a dub for every video in the course that needs one.

    A video is skipped when it has no transcript in the language, when its
    dub is speaking or transcoding, or when its ready dub was made from the
    current transcript (a pending dub is queued again; the task's claim
    keeps it from running twice). A ready dub made from an older transcript is stale:
    it is reported, and re-dubbed only with ``force``. ``force`` also
    re-queues dubs whose worker or poll chain died. With ``swap``, once no dub
    of the run is in progress (or the watch times out), its videos are
    swapped to their ready dubs. Returns counts by outcome.
    """
    language = check_dubbable(course_key, language)
    counts: Counter = Counter()
    video_ids = course_source_video_ids(course_key)
    for video_id in video_ids:
        try:
            outcome = _queue_video_dub(video_id, language, force=force, swap=swap)
        except Exception:
            # One bad video (a VAL read error, a broker hiccup) must not stop
            # the rest of the course; a re-run picks it up again.
            logger.exception("Could not queue a dub for %s", video_id)
            outcome = "queue_failed"
        counts[outcome] += 1
    if not swap:
        return counts
    from ol_openedx_course_translations.dubbing.tasks import (  # noqa: PLC0415
        queue_swap_watch,
    )

    # After commit, so the watcher sees the dubs just marked pending.
    on_commit(lambda: queue_swap_watch([str(course_key), language, video_ids]))
    return counts


def _encodings(folder_url: str) -> list[dict]:
    return [
        {
            "profile": "hls",
            "url": f"{folder_url}/{HLS_MANIFEST}",
            "file_size": 0,
            "bitrate": 0,
        },
        {
            "profile": "desktop_mp4",
            "url": f"{folder_url}/{MP4_FILENAME}",
            "file_size": 0,
            "bitrate": MP4_BITRATE // BITS_PER_KILOBIT,
        },
    ]


def storage_folder(dub: DubbedVideo, version: int) -> str:
    """Return the S3 key prefix of one version of a dub."""
    prefix = dubbing_settings()["storage_prefix"].strip("/")
    return f"{prefix}/{dub.dubbed_edx_video_id}/{version}"


def public_url(key: str) -> str:
    """Return the public URL of an object in the dubbing bucket."""
    conf = dubbing_settings()
    base = conf["public_base_url"] or (
        f"https://{conf['storage_bucket']}.s3.amazonaws.com"
    )
    return f"{base.rstrip('/')}/{key}"


def save_transcript(video_id: str, language: str, content: bytes) -> None:
    """Create or replace a video's SRT transcript in VAL."""
    from edxval.api import create_or_update_video_transcript  # noqa: PLC0415

    create_or_update_video_transcript(
        video_id,
        language,
        {"provider": "Custom", "file_format": "srt", "language_code": language},
        ContentFile(content),
    )


def publish_dub_to_val(dub: DubbedVideo) -> bool:
    """
    Point the dub's VAL video at its current version and write its transcript.

    Creates the VAL video on the first dub and updates its encodings on a
    re-dub, keeping the same id. Courses are linked at swap time, never here:
    VAL re-saves the course links it is given and would break its unique rule.

    The dub row is locked for the whole publish, and nothing is published if
    another poll chain has meanwhile failed this version (it may be deleting
    the files). Returns whether it published.
    """
    from edxval.api import (  # noqa: PLC0415
        create_video,
        get_video_info,
        is_video_available,
        update_video,
    )

    source = get_video_info(dub.source_edx_video_id)
    video_data = {
        "edx_video_id": dub.dubbed_edx_video_id,
        "client_video_id": source["client_video_id"],
        "duration": source["duration"],
        "status": VAL_STATUS,
        "encoded_videos": _encodings(public_url(storage_folder(dub, dub.version))),
        "courses": [],
    }
    with transaction.atomic():
        locked = DubbedVideo.objects.select_for_update().get(pk=dub.pk)
        if (
            locked.status != DubbedVideo.Status.TRANSCODING
            or locked.version != dub.version
        ):
            return False
        if is_video_available(dub.dubbed_edx_video_id):
            update_video(video_data)
        else:
            create_video(video_data)
        save_transcript(
            dub.dubbed_edx_video_id,
            dub.language,
            dub.dubbed_transcript.encode("utf-8"),
        )
        dub.live_version = dub.version
        dub.status = DubbedVideo.Status.READY
        dub.error = ""
        # Named fields only: a full save would undo a concurrent redub_after_job.
        dub.save(update_fields=["live_version", "status", "error", "updated_at"])
    return True


def _enable_hls(course_key: CourseKey) -> bool:
    from openedx.core.djangoapps.video_config.models import (  # noqa: PLC0415
        CourseHLSPlaybackEnabledFlag,
        HLSPlaybackEnabledFlag,
    )

    if not HLSPlaybackEnabledFlag.is_enabled():
        logger.warning("HLS playback is off site-wide; dubs play the mp4 only")
        return False
    if HLSPlaybackEnabledFlag.feature_enabled(course_key):
        return False
    CourseHLSPlaybackEnabledFlag.objects.create(course_id=course_key, enabled=True)
    return True


def _save_block(store, block, user_id: int) -> bool:
    """Save a block, publishing it only if it had no other unpublished edits."""
    was_clean = store.has_published_version(block) and not store.has_changes(block)
    store.update_item(block, user_id)
    if was_clean:
        store.publish(block.location, user_id)
    return was_clean


def _swap_block(store, block, dub: DubbedVideo, course_key: CourseKey) -> bool:
    """
    Point one block at its dub, saving its old settings for undo.

    Returns whether the block was published.
    """
    from edxval.models import CourseVideo, Video  # noqa: PLC0415
    from xmodule.modulestore import ModuleStoreEnum  # noqa: PLC0415

    # Raises Video.DoesNotExist before anything is written.
    dub_video = Video.objects.get(edx_video_id=dub.dubbed_edx_video_id)
    # The undo row is saved (not rolled back) before the modulestore write: if
    # the save or publish then fails, undo can still restore the block, and a
    # block left unchanged reads as already restored and is settled by undo.
    DubbedVideoSwap.objects.update_or_create(
        usage_key=block.location,
        defaults={
            "course_id": course_key,
            "dubbed_video": dub,
            "active": True,
            "old_edx_video_id": block.edx_video_id,
            "old_fields": {f: getattr(block, f) for f in SWAPPED_FIELDS},
        },
    )
    CourseVideo.objects.get_or_create(course_id=str(course_key), video=dub_video)
    block.edx_video_id = dub.dubbed_edx_video_id
    block.html5_sources = []
    # The dub's transcript comes from VAL; leftover entries for the source
    # video would list the language twice in the player.
    block.transcripts = {}
    for field_name in YOUTUBE_FIELDS:
        setattr(block, field_name, "")
    return _save_block(store, block, ModuleStoreEnum.UserID.mgmt_command)


def swap_course(
    course_key: CourseKey,
    *,
    language: str | None = None,
    dry_run: bool = False,
    source_ids: list[str] | None = None,
) -> Counter:
    """
    Switch every video block that has a ready dub over to the dub.

    ``source_ids`` limits it to the dubs of those source videos.

    Saves each block's video id, html5 sources, transcripts and YouTube ids for
    undo (replacing any older saved row for the block, e.g. after a re-import),
    clears them so the player only uses VAL, links the dub to the course in
    VAL, and turns on HLS for the course when HLS is on site-wide. A block with other
    unpublished edits is saved but not published.
    """
    from edxval.models import Video  # noqa: PLC0415
    from xmodule.modulestore.django import modulestore  # noqa: PLC0415

    language = course_language(course_key, language)
    ready = {
        d.source_edx_video_id: d
        # A dub whose re-dub is pending or failed still has a live version.
        for d in DubbedVideo.objects.filter(
            language=language,
            live_version__isnull=False,
            **({} if source_ids is None else {"source_edx_video_id__in": source_ids}),
        ).defer("dubbed_transcript")
    }
    by_dub_id = {d.dubbed_edx_video_id: d for d in ready.values()}
    dub_ids = set(by_dub_id)
    counts: Counter = Counter()
    if not ready:
        # Nothing to swap in; most translated runs have no dubs at all.
        return counts
    store = modulestore()
    with store.bulk_operations(course_key):
        for block in _video_blocks(course_key):
            video_id = (block.edx_video_id or "").strip()
            if video_id in dub_ids:
                counts["already_swapped"] += 1
                if not dry_run:
                    _track_already_swapped(block, by_dub_id[video_id], course_key)
                continue
            dub = ready.get(video_id)
            if dub is None:
                counts["no_ready_dub"] += 1
                continue
            if not dry_run:
                try:
                    published = _swap_block(store, block, dub, course_key)
                except Video.DoesNotExist:
                    # A ready dub whose VAL video is gone; re-dub it.
                    logger.warning("Dub %s has no VAL video; not swapped", dub)
                    counts["dub_missing_in_val"] += 1
                    continue
                if not published:
                    counts["left_unpublished"] += 1
            counts["swapped"] += 1
    if counts["swapped"] and not dry_run and _enable_hls(course_key):
        counts["hls_enabled"] += 1
    return counts


def _track_already_swapped(block, dub: DubbedVideo, course_key: CourseKey) -> None:
    """
    Make sure undo knows about a block that already plays a dub.

    A block back on the dub after an undo (its draft discarded) counts as
    swapped again; a block with no row (duplicated or copied in Studio from a
    swapped one) gets one, so undo puts it back on the source video.
    """
    swap, created = DubbedVideoSwap.objects.get_or_create(
        usage_key=block.location,
        defaults={
            "course_id": course_key,
            "dubbed_video": dub,
            "old_edx_video_id": dub.source_edx_video_id,
            "old_fields": {},
        },
    )
    if not created and not swap.active:
        DubbedVideoSwap.objects.filter(pk=swap.pk).update(active=True)


def undo_course_swap(course_key: CourseKey, *, dry_run: bool = False) -> Counter:
    """
    Put back the video settings saved by ``swap_course``.

    A row is dropped only when it is done with: its block is gone or now plays
    a third video (kept, inactive, while the published block still plays the
    dub), or it reads back restored on both the draft and the published
    branch. A block already back on its old video keeps its row for
    SWAP_IN_FLIGHT, since a swap still running may not have written the block
    yet; after that the row is settled once the published block agrees.

    HLS turned on by the swap is left on: the source videos play over HLS
    too.
    """
    from xmodule.modulestore import ModuleStoreEnum  # noqa: PLC0415
    from xmodule.modulestore.django import modulestore  # noqa: PLC0415
    from xmodule.modulestore.exceptions import ItemNotFoundError  # noqa: PLC0415

    counts: Counter = Counter()
    store = modulestore()
    user_id = ModuleStoreEnum.UserID.mgmt_command
    swaps = DubbedVideoSwap.objects.filter(course_id=course_key).select_related(
        "dubbed_video"
    )
    obsolete, restored, settle = [], [], []
    with store.bulk_operations(course_key):
        for swap in swaps:
            try:
                block = store.get_item(swap.usage_key)
            except ItemNotFoundError:
                counts["block_gone"] += 1
                obsolete.append(swap)
                continue
            if block.edx_video_id == swap.old_edx_video_id:
                counts["already_restored"] += 1
                # An earlier undo left it for an unpublished draft; settle it
                # once that is published (no swap can still be writing it).
                if swap.updated_at < timezone.now() - SWAP_IN_FLIGHT:
                    settle.append(swap)
                continue
            if block.edx_video_id != swap.dubbed_video.dubbed_edx_video_id:
                counts["changed_since_swap"] += 1
                obsolete.append(swap)
                continue
            counts["restored"] += 1
            if dry_run:
                continue
            block.edx_video_id = swap.old_edx_video_id
            for field_name, value in swap.old_fields.items():
                setattr(block, field_name, value)
            if not _save_block(store, block, user_id):
                counts["left_unpublished"] += 1
            restored.append(swap)
    if not dry_run:
        _settle_undo_rows(store, course_key, obsolete, restored, counts)
        _settle_earlier_undos(store, course_key, settle)
    return counts


def _mark_undone(swap: DubbedVideoSwap) -> None:
    """Keep an undo row for settling later, but stop counting it as swapped."""
    DubbedVideoSwap.objects.filter(pk=swap.pk).update(active=False)


def _settle_earlier_undos(store, course_key: CourseKey, swaps: list) -> None:
    """
    Drop rows an earlier undo restored but kept for an unpublished draft.

    The draft is already back on the old video; once the published block is
    too (or was never published), nothing plays the dub and the run no longer
    counts as swapped.
    """
    for swap in swaps:
        published = _published_video_id(store, course_key, swap.usage_key)
        if published in (swap.old_edx_video_id, None):
            swap.delete()


def _published_video_id(store, course_key: CourseKey, usage_key) -> str | None:
    """Return the published block's video id, or None if never published."""
    from xmodule.modulestore import ModuleStoreEnum  # noqa: PLC0415
    from xmodule.modulestore.exceptions import ItemNotFoundError  # noqa: PLC0415

    try:
        with store.branch_setting(ModuleStoreEnum.Branch.published_only, course_key):
            return store.get_item(usage_key).edx_video_id
    except ItemNotFoundError:
        return None


def _settle_undo_rows(
    store, course_key: CourseKey, obsolete: list, restored: list, counts: Counter
) -> None:
    """
    Delete undo rows that are done with.

    A restored block's row is dropped only once both branches read back the
    old video: split can discard a bulk write that collided with a concurrent
    Studio save, and a block left unpublished still plays the dub until it is
    published (or its draft is discarded, which would bring the dub back).
    """
    for swap in obsolete:
        # The draft moved on, but the published block may still play the dub;
        # keep the row so undo can restore it once that is published.
        dub_id = swap.dubbed_video.dubbed_edx_video_id
        if _published_video_id(store, course_key, swap.usage_key) == dub_id:
            counts["published_still_dubbed"] += 1
            _mark_undone(swap)
            continue
        swap.delete()
    for swap in restored:
        old = swap.old_edx_video_id
        draft_ok = store.get_item(swap.usage_key).edx_video_id == old
        published = _published_video_id(store, course_key, swap.usage_key)
        if draft_ok and published in (old, None):
            swap.delete()
        elif draft_ok:
            # Kept for the unpublished draft, but the run is no longer swapped.
            _mark_undone(swap)
        else:
            counts["restored"] -= 1
            counts["restore_lost"] += 1
