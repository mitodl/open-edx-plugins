"""AI dubbing: timing, TTS, MediaConvert settings, queueing and the swap."""

import datetime as dt
import json
import shutil
from collections import Counter
from itertools import pairwise
from pathlib import Path
from unittest import mock

import pytest
import requests
import srt
from botocore.exceptions import ClientError, EndpointConnectionError, NoCredentialsError
from celery.exceptions import Retry
from django.test import override_settings
from django.utils import timezone
from ol_openedx_course_translations.dubbing import api, aws, ovs, timing, tts
from ol_openedx_course_translations.dubbing import audio as audio_mod
from ol_openedx_course_translations.dubbing import conf as dubbing_conf
from ol_openedx_course_translations.dubbing import tasks as dubbing_tasks
from ol_openedx_course_translations.models import (
    CourseTranslationLog,
    DubbedVideo,
    DubbedVideoSwap,
)
from ol_openedx_course_translations.providers import llm_providers
from opaque_keys.edx.keys import CourseKey

COURSE = CourseKey.from_string("course-v1:MITx+T1+2026_zh")
DUB_SETTINGS = {
    "storage_bucket": "bucket",
    "mediaconvert_queue_arn": "q",
    "mediaconvert_role_arn": "r",
}


@pytest.fixture(autouse=True)
def _openrouter_key(settings):
    """Dubbing refuses to run without a TTS key; tests that need none clear it."""
    settings.COURSE_DUBBING_OPENROUTER_API_KEY = "test-key"  # pragma: allowlist secret


def _cue(index, text):
    return srt.Subtitle(
        index, dt.timedelta(seconds=index), dt.timedelta(seconds=index + 1), text
    )


# --- sentence-level subtitle batching ------------------------------------


@pytest.mark.parametrize(
    ("texts", "start", "batch_size", "expected"),
    [
        # cut back to the last cue that ends a sentence
        (["To begin", "we look.", "Then we", "move on", "to heat."], 0, 4, 2),
        # no sentence end inside the batch: forced cut at batch_size
        (["one", "two", "three", "four", "five"], 0, 3, 3),
        # the last batch always runs to the end
        (["a.", "b", "c"], 1, 5, 3),
        # closing quotes after the full stop still end a sentence
        (["He said 'go.'", "Next", "more"], 0, 2, 1),
    ],
)
def test_subtitle_batch_end_cuts_at_sentence_end(texts, start, batch_size, expected):
    cues = [_cue(i, t) for i, t in enumerate(texts, 1)]
    assert llm_providers.subtitle_batch_end(cues, start, batch_size) == expected


@override_settings(COURSE_TRANSLATIONS_SENTENCE_LEVEL_SUBTITLES=False)
def test_subtitle_batch_end_fixed_slices_when_off():
    cues = [_cue(i, t) for i, t in enumerate(["a.", "b", "c", "d"], 1)]
    assert llm_providers.subtitle_batch_end(cues, 0, 3) == 3  # noqa: PLR2004


def test_smaller_subtitle_batch_stops_at_floor():
    smaller = llm_providers.LLMProvider._smaller_subtitle_batch  # noqa: SLF001
    assert smaller(50) == 25  # noqa: PLR2004
    assert smaller(12) == 10  # noqa: PLR2004
    assert smaller(10) == 10  # noqa: PLR2004
    assert smaller(4) == 4  # noqa: PLR2004
    with override_settings(COURSE_TRANSLATIONS_SENTENCE_LEVEL_SUBTITLES=False):
        assert smaller(3) == 1


def test_subtitle_prompt_uses_sentence_rules_by_default():
    provider = llm_providers.OpenAIProvider("key", "gpt-test")
    prompt = provider._get_subtitle_system_prompt("zh_HANS")  # noqa: SLF001
    assert "Translate each whole sentence" in prompt
    assert "Do NOT merge" not in prompt
    with override_settings(COURSE_TRANSLATIONS_SENTENCE_LEVEL_SUBTITLES=False):
        prompt = provider._get_subtitle_system_prompt("zh_HANS")  # noqa: SLF001
    assert "Do NOT merge" in prompt


# --- timing ----------------------------------------------------------------


def test_cues_from_srt_and_sjson():
    srt_text = "1\n00:00:00,000 --> 00:00:02,000\n讲师：为了介绍，\n\n2\n00:00:02,000 --> 00:00:04,500\n这个模型。\n"  # noqa: E501, RUF001
    sjson = json.dumps(
        {
            "start": [0, 2000],
            "end": [2000, 4500],
            "text": ["讲师：为了介绍，", "这个模型。"],  # noqa: RUF001
        }
    )
    for content in (srt_text.encode(), sjson.encode()):
        cues = timing.cues_from_transcript(content)
        assert [(c.start, c.end) for c in cues] == [(0, 2), (2, 4.5)]
        groups = timing.group_sentences(cues)
        assert len(groups) == 1
        assert timing.spoken_text([c.text for c in groups[0]]) == "为了介绍，这个模型。"  # noqa: RUF001


def test_join_keeps_spaces_between_latin_words():
    assert timing.spoken_text(["INSTRUCTOR: To introduce", "the model."]) == (
        "To introduce the model."
    )


def test_plan_dub_stretches_places_and_retimes():
    groups = [
        [timing.Cue(0, 2, "ab"), timing.Cue(2, 4, "cd")],
        [timing.Cue(5, 6, "e")],
        [timing.Cue(6, 7, "f")],
    ]
    # sentence 1 is short (slowed to 0.8), sentence 2 needs 2x (capped at 1.3)
    plan = timing.plan_dub(groups, [2.0, 2.0, 1.0], min_speed=0.8, max_speed=1.3)
    (start1, speed1), (start2, speed2), (start3, _) = plan.placements
    assert (start1, speed1) == (0, 0.8)
    assert (start2, speed2) == (5, 1.3)
    assert start3 == pytest.approx(5 + 2 / 1.3)  # pushed late, never overlapping
    # cues inside sentence 1 split by characters over the stretched clip
    assert plan.cues[1].start == pytest.approx(1.25)
    assert plan.metrics["cues_late"] == 1
    assert plan.metrics["max_speed"] == 1.3  # noqa: PLR2004
    rendered = list(srt.parse(timing.render_srt(plan.cues)))
    assert [c.content for c in rendered] == ["ab", "cd", "e", "f"]
    assert all(a.end <= b.start for a, b in pairwise(rendered))


# --- TTS -------------------------------------------------------------------


def _response(status, content=b"", content_type="audio/mpeg"):
    response = requests.Response()
    response.status_code = status
    response._content = content  # noqa: SLF001
    response.headers["content-type"] = content_type
    return response


@mock.patch.object(tts.time, "sleep")
def test_speak_retries_rate_limit_then_succeeds(mock_sleep):
    session = mock.Mock()
    session.post.side_effect = [
        _response(429, b"slow down", "text/plain"),
        _response(200, b"mp3"),
    ]
    audio = tts.speak("你好", api_key="k", model="m", voice="v", session=session)
    assert audio == b"mp3"
    mock_sleep.assert_called_once()
    body = session.post.call_args.kwargs["json"]
    assert body == {
        "model": "m",
        "input": "你好",
        "voice": "v",
        "response_format": "mp3",
    }


def test_speak_raises_voice_not_found_with_body_and_no_retry():
    session = mock.Mock()
    session.post.return_value = _response(404, b"voice gone", "text/plain")
    with pytest.raises(tts.VoiceNotFoundError, match="voice gone"):
        tts.speak("x", api_key="k", model="m", voice="v", session=session)
    assert session.post.call_count == 1


@pytest.mark.django_db
def test_lost_voice_redubs_whole_video_with_fallback(tmp_path):
    dub = DubbedVideo(source_edx_video_id="src-1", language="zh-Hans")
    conf = {
        **dubbing_conf.DEFAULTS,
        "voices": {"zh-Hans": "main"},
        "fallback_voices": {"zh-Hans": "spare"},
    }
    calls = []

    def speak(text, *, voice, **_):
        calls.append((text, voice))
        if voice == "main" and text == "b":
            msg = "gone"
            raise tts.VoiceNotFoundError(msg)
        return b"mp3"

    with (
        mock.patch.object(dubbing_tasks.tts, "speak", side_effect=speak),
        mock.patch.object(dubbing_tasks.audio, "decode", return_value=b"pcm"),
        mock.patch.object(
            dubbing_tasks.tempfile, "gettempdir", return_value=str(tmp_path)
        ),
    ):
        pcms = dubbing_tasks._speak_sentences(["a", "b"], dub, conf)  # noqa: SLF001
    assert pcms == [b"pcm", b"pcm"]
    assert calls[-2:] == [("a", "spare"), ("b", "spare")]
    assert dub.voice == "spare"


def test_speak_does_not_retry_client_errors():
    session = mock.Mock()
    session.post.return_value = _response(400, b"bad", "text/plain")
    with pytest.raises(tts.TTSError):
        tts.speak("x", api_key="k", model="m", voice="v", session=session)
    assert session.post.call_count == 1


# --- MediaConvert ----------------------------------------------------------


def test_job_settings_adds_external_audio_and_destinations():
    job = aws.job_settings(
        "s3://ovs/abc/video.mp4", "s3://b/p/1/audio.wav", "s3://b/p/1/"
    )
    job_input = job["Inputs"][0]
    assert job_input["FileInput"] == "s3://ovs/abc/video.mp4"
    selector = job_input["AudioSelectors"]["Audio Selector 1"]
    assert selector["ExternalAudioFileInput"] == "s3://b/p/1/audio.wav"
    hls, mp4 = job["OutputGroups"]
    assert (
        hls["OutputGroupSettings"]["HlsGroupSettings"]["Destination"]
        == "s3://b/p/1/video"
    )
    assert [o["NameModifier"] for o in hls["Outputs"]] == [
        "_HLS2M",
        "_HLS1.5M",
        "_HLS400k",
    ]
    assert (
        mp4["OutputGroupSettings"]["FileGroupSettings"]["Destination"]
        == "s3://b/p/1/video"
    )
    # the template itself is untouched
    assert aws.JOB_SETTINGS_TEMPLATE["Inputs"][0]["FileInput"] is None


# --- queueing --------------------------------------------------------------


@pytest.mark.django_db
@override_settings(COURSE_DUBBING=DUB_SETTINGS)
@mock.patch.object(
    api, "course_source_video_ids", return_value=["v1", "v2", "v3", "v4"]
)
@mock.patch.object(api, "course_language", return_value="zh-Hans")
@mock.patch.object(api, "queue_dub")
def test_queue_course_dubs_skips_up_to_date_and_reports_stale(
    queue_dub, mock_language, mock_videos
):
    transcripts = {"v1": b"one", "v2": b"two", "v3": b"three", "v4": None}
    DubbedVideo.objects.create(
        source_edx_video_id="v2",
        language="zh-Hans",
        status=DubbedVideo.Status.READY,
        srt_sha256=api.transcript_sha256(b"two"),
    )
    DubbedVideo.objects.create(
        source_edx_video_id="v3",
        language="zh-Hans",
        status=DubbedVideo.Status.READY,
        srt_sha256=api.transcript_sha256(b"older"),
    )
    with mock.patch.object(
        api, "get_transcript", side_effect=lambda v, _: transcripts[v]
    ):
        counts = api.queue_course_dubs(COURSE)
        assert counts == Counter(queued=1, up_to_date=1, stale=1, no_transcript=1)
        forced = api.queue_course_dubs(COURSE, force=True)
    assert forced["queued"] == 2  # noqa: PLR2004  v1 again (still pending in the mock) and stale v3
    mock_language.assert_called()
    mock_videos.assert_called()
    assert queue_dub.call_count == 3  # noqa: PLR2004


@pytest.mark.django_db
@override_settings(COURSE_DUBBING=DUB_SETTINGS)
@mock.patch.object(api, "course_language", return_value="ur")
def test_queue_course_dubs_needs_a_voice(mock_language):
    with pytest.raises(api.DubbingError):
        api.queue_course_dubs(COURSE)
    mock_language.assert_called_once()


@pytest.mark.parametrize(
    ("dubbing", "key", "missing"),
    [
        (DUB_SETTINGS, "", "COURSE_DUBBING_OPENROUTER_API_KEY"),
        *[
            ({**DUB_SETTINGS, name: ""}, "k", f"COURSE_DUBBING.{name}")
            for name in DUB_SETTINGS
        ],
    ],
)
def test_check_dubbable_needs_every_setting(dubbing, key, missing):
    with (
        override_settings(
            COURSE_DUBBING=dubbing, COURSE_DUBBING_OPENROUTER_API_KEY=key
        ),
        mock.patch.object(api, "course_language") as language,
        pytest.raises(api.DubbingError, match=missing),
    ):
        api.check_dubbable(COURSE)
    language.assert_not_called()


@pytest.mark.django_db
@override_settings(COURSE_DUBBING=DUB_SETTINGS)
def test_queue_course_dubs_queues_the_swap_after_commit(
    django_capture_on_commit_callbacks,
):
    with (
        mock.patch.object(api, "course_source_video_ids", return_value=["v1"]),
        mock.patch.object(api, "course_language", return_value="zh-Hans"),
        mock.patch.object(api, "get_transcript", return_value=None),
        mock.patch.object(dubbing_tasks.swap_when_dubbed, "apply_async") as watch,
    ):
        # The callbacks list is filled when the block exits.
        with django_capture_on_commit_callbacks() as callbacks:
            api.queue_course_dubs(COURSE)
        watch.assert_not_called()
        for callback in callbacks:
            callback()
    watch.assert_called_once_with(
        args=[str(COURSE), "zh-Hans", ["v1"]],
        queue="edx.cms.core.default",
        countdown=0,
    )


@pytest.mark.django_db
@override_settings(COURSE_DUBBING=DUB_SETTINGS)
def test_no_swap_queues_no_auto_swap(django_capture_on_commit_callbacks):
    with (
        mock.patch.object(api, "course_source_video_ids", return_value=["v1"]),
        mock.patch.object(api, "course_language", return_value="zh-Hans"),
        mock.patch.object(api, "get_transcript", return_value=None),
        mock.patch.object(dubbing_tasks.swap_when_dubbed, "apply_async") as watch,
        django_capture_on_commit_callbacks(execute=True),
    ):
        api.queue_course_dubs(COURSE, swap=False)
    watch.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("swapped", "expected"),
    # A dub in VAL but never swapped (a rejected preview) can be re-made; a
    # row kept inactive by undo means a branch may still play it.
    [(None, "queued"), (False, "live_not_redubbed"), (True, "live_not_redubbed")],
)
def test_no_swap_never_redubs_a_dub_a_run_plays(swapped, expected):
    dub = DubbedVideo.objects.create(
        source_edx_video_id="v1",
        language="zh-Hans",
        status=DubbedVideo.Status.FAILED,
        live_version=1,
    )
    if swapped is not None:
        DubbedVideoSwap.objects.create(
            usage_key=COURSE.make_usage_key("video", "b1"),
            course_id=COURSE,
            dubbed_video=dub,
            old_edx_video_id="v1",
            old_fields={},
            active=swapped,
        )
    with (
        mock.patch.object(api, "get_transcript", return_value=b"srt"),
        mock.patch.object(api, "queue_dub", return_value=True) as queue,
    ):
        outcome = api._queue_video_dub("v1", "zh-Hans", force=True, swap=False)  # noqa: SLF001
    assert outcome == expected
    assert queue.called is (expected == "queued")


@pytest.mark.parametrize(("flag", "swap"), [([], True), (["--no-swap"], False)])
def test_dub_command_passes_no_swap(flag, swap):
    from django.core.management import call_command  # noqa: PLC0415
    from ol_openedx_course_translations.management.commands import (  # noqa: PLC0415
        dub_course_videos,
    )

    with mock.patch.object(
        dub_course_videos, "queue_course_dubs", return_value=Counter(queued=1)
    ) as queue:
        call_command("dub_course_videos", str(COURSE), *flag, stdout=mock.Mock())
    assert queue.call_args.kwargs["swap"] is swap


@pytest.mark.django_db
@override_settings(COURSE_DUBBING=DUB_SETTINGS)
def test_a_lost_auto_swap_does_not_fail_queueing(django_capture_on_commit_callbacks):
    with (
        mock.patch.object(api, "course_source_video_ids", return_value=["v1"]),
        mock.patch.object(api, "course_language", return_value="zh-Hans"),
        mock.patch.object(api, "get_transcript", return_value=None),
        mock.patch.object(
            dubbing_tasks.swap_when_dubbed,
            "apply_async",
            side_effect=ConnectionError("broker down"),
        ),
        mock.patch.object(dubbing_tasks.logger, "exception") as log,
        django_capture_on_commit_callbacks(execute=True),
    ):
        counts = api.queue_course_dubs(COURSE)
    assert counts == Counter(no_transcript=1)
    assert "swap_dubbed_videos" in log.call_args.args[0]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("status", "attempt", "swaps", "requeues"),
    [
        (DubbedVideo.Status.PENDING, 1, False, True),
        (DubbedVideo.Status.SPEAKING, 1, False, True),
        (DubbedVideo.Status.TRANSCODING, 1, False, True),
        # Out of patience: swap what is ready instead of waiting forever.
        (DubbedVideo.Status.PENDING, dubbing_tasks.SWAP_WATCH_MAX_POLLS, True, False),
        (DubbedVideo.Status.FAILED, 1, True, False),
        (DubbedVideo.Status.READY, 1, True, False),
    ],
)
def test_swap_when_dubbed_waits_for_dubs_in_progress(status, attempt, swaps, requeues):
    DubbedVideo.objects.create(
        source_edx_video_id="v1", language="zh-Hans", status=status
    )
    # Another language's dub, or another run's video, does not hold it back.
    DubbedVideo.objects.create(
        source_edx_video_id="v1", language="es", status=DubbedVideo.Status.SPEAKING
    )
    DubbedVideo.objects.create(
        source_edx_video_id="v9", language="zh-Hans", status=DubbedVideo.Status.SPEAKING
    )
    with (
        mock.patch.object(dubbing_tasks, "swap_course", return_value=Counter()) as swap,
        mock.patch.object(dubbing_tasks.swap_when_dubbed, "apply_async") as requeue,
    ):
        dubbing_tasks.swap_when_dubbed(str(COURSE), "zh-Hans", ["v1"], attempt)
    assert swap.called is swaps
    assert requeue.called is requeues
    if swaps:
        swap.assert_called_once_with(COURSE, language="zh-Hans", source_ids=["v1"])
    if requeues:
        assert requeue.call_args.kwargs == {
            "args": [str(COURSE), "zh-Hans", ["v1"], 2, 1],
            "queue": "edx.cms.core.default",
            "countdown": 60,
        }


@pytest.mark.django_db
@pytest.mark.parametrize("ready", [True, False])
def test_swap_when_dubbed_logs_a_lost_chain_or_swap(ready):
    status = DubbedVideo.Status.READY if ready else DubbedVideo.Status.SPEAKING
    DubbedVideo.objects.create(
        source_edx_video_id="v1", language="zh-Hans", status=status
    )
    with (
        mock.patch.object(dubbing_tasks, "swap_course", side_effect=RuntimeError("x")),
        mock.patch.object(
            dubbing_tasks.swap_when_dubbed,
            "apply_async",
            side_effect=ConnectionError("broker down"),
        ),
        mock.patch.object(dubbing_tasks.logger, "exception") as log,
    ):
        dubbing_tasks.swap_when_dubbed(str(COURSE), "zh-Hans", ["v1"])
    assert "swap_dubbed_videos" in log.call_args.args[0]


@pytest.mark.django_db
@pytest.mark.parametrize(("waiting", "requeues"), [(2, True), (1, False)])
def test_swap_when_dubbed_keeps_waiting_while_dubs_finish(waiting, requeues):
    # At the last attempt, a dub finishing since the previous check restarts
    # the wait; no progress means the run is stuck, so swap what is ready.
    DubbedVideo.objects.create(
        source_edx_video_id="v1", language="zh-Hans", status=DubbedVideo.Status.SPEAKING
    )
    with (
        mock.patch.object(dubbing_tasks, "swap_course", return_value=Counter()) as swap,
        mock.patch.object(dubbing_tasks.swap_when_dubbed, "apply_async") as requeue,
    ):
        dubbing_tasks.swap_when_dubbed(
            str(COURSE), "zh-Hans", ["v1"], dubbing_tasks.SWAP_WATCH_MAX_POLLS, waiting
        )
    assert requeue.called is requeues
    assert swap.called is not requeues
    if requeues:
        assert requeue.call_args.kwargs["args"][3:] == [2, 1]


@pytest.mark.django_db
def test_swap_when_dubbed_waits_for_a_redub_queued_after_the_job():
    DubbedVideo.objects.create(
        source_edx_video_id="v1",
        language="zh-Hans",
        status=DubbedVideo.Status.READY,
        redub_after_job=True,
    )
    with (
        mock.patch.object(dubbing_tasks, "swap_course") as swap,
        mock.patch.object(dubbing_tasks.swap_when_dubbed, "apply_async") as requeue,
    ):
        dubbing_tasks.swap_when_dubbed(str(COURSE), "zh-Hans", ["v1"])
    swap.assert_not_called()
    requeue.assert_called_once()


@pytest.mark.django_db
def test_a_dub_task_the_broker_rejects_is_failed_not_left_pending(
    django_capture_on_commit_callbacks,
):
    dub = DubbedVideo.objects.create(
        source_edx_video_id="v1",
        language="zh-Hans",
        status=DubbedVideo.Status.READY,
        live_version=1,
    )
    with (
        mock.patch.object(
            dubbing_tasks.dub_video_task,
            "apply_async",
            side_effect=ConnectionError("broker down"),
        ),
        # In a transaction (as in a bulk admin action) the send is robust.
        django_capture_on_commit_callbacks(execute=True),
    ):
        api.queue_dub(dub)
    dub.refresh_from_db()
    assert dub.status == DubbedVideo.Status.FAILED
    assert dub.live_version == 1


@pytest.mark.django_db
def test_a_failed_dispatch_leaves_a_newer_attempt_alone(
    django_capture_on_commit_callbacks,
):
    dub = DubbedVideo.objects.create(
        source_edx_video_id="v1", language="zh-Hans", status=DubbedVideo.Status.FAILED
    )

    def newer_attempt_then_fail(**_kwargs):
        # Another queueing re-stamps the row before this send fails.
        DubbedVideo.objects.filter(pk=dub.pk).update(updated_at=timezone.now())
        raise ConnectionError

    with (
        mock.patch.object(
            dubbing_tasks.dub_video_task,
            "apply_async",
            side_effect=newer_attempt_then_fail,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        api.queue_dub(dub)
    dub.refresh_from_db()
    assert dub.status == DubbedVideo.Status.PENDING


@pytest.mark.django_db
@pytest.mark.parametrize("atomic", [True, False])
def test_on_commit_is_robust_only_inside_a_transaction(atomic):
    with (
        mock.patch.object(
            api.transaction,
            "get_connection",
            return_value=mock.Mock(in_atomic_block=atomic),
        ),
        mock.patch.object(api.transaction, "on_commit") as on_commit,
    ):
        api.on_commit(print)
    assert on_commit.call_args.kwargs["robust"] is atomic


@pytest.mark.django_db
def test_swap_course_scope_skips_other_videos():
    DubbedVideo.objects.create(
        source_edx_video_id="other", language="zh-Hans", live_version=1
    )
    with mock.patch.object(api, "course_language", return_value="zh-Hans"):
        counts = api.swap_course(COURSE, language="zh-Hans", source_ids=["v1"])
    assert counts == Counter()  # nothing in scope is ready, so no block is read


@pytest.mark.django_db
def test_redub_follow_up_failure_releases_the_auto_swap():
    dub = DubbedVideo.objects.create(
        source_edx_video_id="v1",
        language="zh-Hans",
        status=DubbedVideo.Status.READY,
        redub_after_job=True,
    )
    with mock.patch.object(
        dubbing_tasks, "get_transcript", side_effect=RuntimeError("VAL down")
    ):
        dubbing_tasks._redub_if_requested(dub)  # noqa: SLF001
    dub.refresh_from_db()
    assert dub.redub_after_job is False


@pytest.mark.django_db
def test_swap_when_dubbed_reapplies_swaps_lost_to_concurrent_edits():
    with (
        mock.patch.object(
            dubbing_tasks,
            "swap_course",
            side_effect=[Counter(swapped=2), Counter(swapped=1, already_swapped=1)],
        ) as swap,
        mock.patch.object(dubbing_tasks.logger, "warning") as warning,
    ):
        dubbing_tasks.swap_when_dubbed(str(COURSE), "zh-Hans", ["v1"])
    assert swap.call_count == 2  # noqa: PLR2004
    assert "lost to concurrent edits" in warning.call_args.args[0]


@pytest.mark.django_db
def test_swap_when_dubbed_checks_again_after_a_database_error():
    with (
        mock.patch.object(
            dubbing_tasks.DubbedVideo.objects,
            "filter",
            side_effect=dubbing_tasks.DatabaseError("failover"),
        ),
        mock.patch.object(dubbing_tasks, "swap_course") as swap,
        mock.patch.object(dubbing_tasks.swap_when_dubbed, "apply_async") as requeue,
    ):
        dubbing_tasks.swap_when_dubbed(str(COURSE), "zh-Hans", ["v1"])
    swap.assert_not_called()
    assert requeue.call_args.kwargs["args"][3] == 2  # noqa: PLR2004


@pytest.mark.django_db
@pytest.mark.parametrize("problem", ["left_unpublished", "dub_missing_in_val"])
def test_swap_when_dubbed_warns_about_blocks_left_unpublished(problem):
    with (
        mock.patch.object(
            dubbing_tasks, "swap_course", return_value=Counter({problem: 1})
        ),
        mock.patch.object(dubbing_tasks.logger, "warning") as warning,
    ):
        dubbing_tasks.swap_when_dubbed(str(COURSE), "zh-Hans", ["v1"])
    assert "Publish" in warning.call_args.args[0]


def test_target_course_key_is_read_from_stats():
    log = CourseTranslationLog(command_stats=f"done\nTarget course: {COURSE}\n")
    assert log.target_course_key == COURSE
    assert CourseTranslationLog(command_stats="old run").target_course_key is None


# --- swap ------------------------------------------------------------------


class _Block:
    def __init__(self, video_id, usage):
        self.edx_video_id = video_id
        self.location = usage
        self.html5_sources = ["https://example.com/en.mp4"]
        self.youtube_id_0_75 = ""
        self.youtube_id_1_0 = "abc123"
        self.youtube_id_1_25 = ""
        self.youtube_id_1_5 = ""
        self.transcripts = {"zh-hans": "old.srt"}


@pytest.mark.django_db
def test_swap_and_undo_round_trip():
    usage = COURSE.make_usage_key("video", "intro")
    block = _Block("src-1", usage)
    dub = DubbedVideo.objects.create(
        source_edx_video_id="src-1",
        language="zh-Hans",
        # A failed re-dub keeps its live version, so it is still swapped in.
        status=DubbedVideo.Status.FAILED,
        live_version=1,
    )
    store = mock.MagicMock()
    store.has_published_version.return_value = True
    store.has_changes.return_value = False
    store.get_item.return_value = block
    patches = [
        mock.patch("xmodule.modulestore.django.modulestore", return_value=store),
        mock.patch.object(api, "_video_blocks", return_value=[block]),
        mock.patch.object(api, "_enable_hls", return_value=True),
        mock.patch("edxval.models.Video.objects.get"),
        mock.patch("edxval.models.CourseVideo.objects.get_or_create"),
    ]
    for patch in patches:
        patch.start()
    try:
        assert api.swap_course(COURSE, language="zh_HANS", dry_run=True)["swapped"] == 1
        assert block.edx_video_id == "src-1"
        counts = api.swap_course(COURSE, language="zh_HANS")
        assert counts == Counter(swapped=1, hls_enabled=1)
        assert block.edx_video_id == dub.dubbed_edx_video_id
        assert block.html5_sources == []
        assert block.youtube_id_1_0 == ""
        assert block.transcripts == {}
        store.publish.assert_called_once()
        # running it again changes nothing
        assert api.swap_course(COURSE, language="zh_HANS")["already_swapped"] == 1
        assert api.undo_course_swap(COURSE)["restored"] == 1
    finally:
        mock.patch.stopall()
    assert block.edx_video_id == "src-1"
    assert block.youtube_id_1_0 == "abc123"
    assert block.html5_sources == ["https://example.com/en.mp4"]
    assert block.transcripts == {"zh-hans": "old.srt"}
    assert not DubbedVideoSwap.objects.exists()


# --- dub task --------------------------------------------------------------


@pytest.mark.django_db
@override_settings(
    COURSE_DUBBING={
        "storage_bucket": "bucket",
        "mediaconvert_queue_arn": "q",
        "mediaconvert_role_arn": "r",
        "poll_seconds": 1,
    }
)
def test_dub_video_task_submits_job_and_records_dub(tmp_path):
    dub = DubbedVideo.objects.create(source_edx_video_id="src-1", language="zh-Hans")
    transcript = "1\n00:00:00,000 --> 00:00:02,000\n你好。\n".encode()
    s3 = mock.Mock()
    with (
        mock.patch.object(dubbing_tasks, "get_transcript", return_value=transcript),
        mock.patch.object(dubbing_tasks.tts, "speak", return_value=b"mp3"),
        mock.patch.object(dubbing_tasks.audio, "decode", return_value=b"\0" * 48000),
        mock.patch.object(dubbing_tasks.audio, "stretch", side_effect=lambda p, _: p),
        mock.patch.object(dubbing_tasks.audio, "build_track", return_value=0.0),
        mock.patch.object(
            dubbing_tasks.tempfile, "gettempdir", return_value=str(tmp_path)
        ),
        mock.patch("edxval.api.get_video_info", return_value={"duration": 10.0}),
        mock.patch(
            "edxval.api.get_urls_for_profiles",
            return_value={"hls": None, "desktop_mp4": "https://cdn/x.mp4"},
        ),
        mock.patch.object(dubbing_tasks.aws, "s3_client", return_value=s3),
        mock.patch.object(dubbing_tasks.aws, "mediaconvert_client"),
        mock.patch.object(
            dubbing_tasks.aws, "submit_job", return_value="job-1"
        ) as submit,
        mock.patch.object(dubbing_tasks.poll_dub_job, "apply_async") as poll,
    ):
        dubbing_tasks.dub_video_task.apply(args=[dub.pk])
    dub.refresh_from_db()
    assert dub.status == DubbedVideo.Status.TRANSCODING, dub.error
    assert (dub.version, dub.mediaconvert_job_id, dub.characters) == (1, "job-1", 3)
    assert dub.source_kind == DubbedVideo.SourceKind.DESKTOP_MP4
    assert "你好。" in dub.dubbed_transcript
    settings = submit.call_args.kwargs["settings"]
    assert settings["Inputs"][0]["FileInput"] == "https://cdn/x.mp4"
    s3.upload_file.assert_called_once()
    poll.assert_called_once()


@pytest.mark.django_db
@override_settings(COURSE_DUBBING=DUB_SETTINGS)
def test_dub_video_task_fails_whole_video_on_tts_error(tmp_path):
    dub = DubbedVideo.objects.create(source_edx_video_id="src-1", language="zh-Hans")
    transcript = "1\n00:00:00,000 --> 00:00:02,000\n你好。\n".encode()
    with (
        mock.patch.object(dubbing_tasks, "get_transcript", return_value=transcript),
        mock.patch.object(
            dubbing_tasks, "_resolve_source", return_value=("m", "desktop_mp4")
        ),
        mock.patch("edxval.api.get_video_info", return_value={"duration": 10.0}),
        mock.patch.object(dubbing_tasks.tts, "speak", side_effect=tts.TTSError("boom")),
        mock.patch.object(
            dubbing_tasks.tempfile, "gettempdir", return_value=str(tmp_path)
        ),
        mock.patch.object(dubbing_tasks.aws, "s3_client") as s3,
    ):
        dubbing_tasks.dub_video_task.apply(args=[dub.pk])
    s3.return_value.delete_object.assert_called_once()
    dub.refresh_from_db()
    assert dub.status == DubbedVideo.Status.FAILED
    assert "boom" in dub.error


# --- polling and publishing ------------------------------------------------

POLL_SETTINGS = {"storage_bucket": "bucket", "storage_prefix": "media/dubbed-videos"}


def _transcoding_dub(**fields):
    return DubbedVideo.objects.create(
        source_edx_video_id="src-1",
        language="zh-Hans",
        status=DubbedVideo.Status.TRANSCODING,
        mediaconvert_job_id="job-1",
        **fields,
    )


def _poll(dub, status, *, publish=None, attempt=1, outputs=False):
    s3 = mock.Mock()
    if not outputs:
        s3.head_object.side_effect = _client_error("404", 404)
    with (
        override_settings(COURSE_DUBBING=POLL_SETTINGS),
        mock.patch.object(dubbing_tasks.aws, "s3_client", return_value=s3),
        mock.patch.object(dubbing_tasks.aws, "mediaconvert_client"),
        mock.patch.object(dubbing_tasks.aws, "job_status", side_effect=[status]),
        mock.patch.object(dubbing_tasks.aws, "delete_prefix") as delete_prefix,
        mock.patch.object(
            dubbing_tasks, "publish_dub_to_val", side_effect=publish, return_value=True
        ) as publish_mock,
        mock.patch.object(dubbing_tasks.poll_dub_job, "apply_async") as requeue,
    ):
        dubbing_tasks.poll_dub_job.apply(args=[dub.pk, attempt])
    dub.refresh_from_db()
    return s3, delete_prefix, publish_mock, requeue


@pytest.mark.django_db
def test_poll_redub_deletes_only_the_old_version():
    dub = _transcoding_dub(version=2, live_version=1)
    with mock.patch.object(
        dubbing_tasks.delete_dub_version, "apply_async"
    ) as scheduled:
        s3, delete_prefix, publish, _ = _poll(dub, ("COMPLETE", ""))
    publish.assert_called_once()
    folder = f"media/dubbed-videos/{dub.dubbed_edx_video_id}"
    # The old version is kept for a grace period, then deleted by a task.
    delete_prefix.assert_not_called()
    scheduled.assert_called_once()
    assert scheduled.call_args.kwargs["args"] == [dub.pk, 1]
    assert scheduled.call_args.kwargs["queue"] == "edx.cms.core.default"
    assert scheduled.call_args.kwargs["countdown"] >= 3600  # noqa: PLR2004
    s3.delete_object.assert_called_once_with(
        Bucket="bucket", Key=f"{folder}/2/audio.wav"
    )


@pytest.mark.django_db
def test_poll_first_dub_deletes_no_version():
    dub = _transcoding_dub(version=1)
    _, delete_prefix, _, _ = _poll(dub, ("COMPLETE", ""))
    delete_prefix.assert_not_called()


@pytest.mark.django_db
def test_poll_requeues_while_running():
    dub = _transcoding_dub(version=1)
    _, _, publish, requeue = _poll(dub, ("PROGRESSING", ""), attempt=3)
    assert requeue.call_args.kwargs["args"] == [dub.pk, 4]
    publish.assert_not_called()
    assert dub.status == DubbedVideo.Status.TRANSCODING


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("status", "attempt"),
    [(("ERROR", "bad input"), 1), (("PROGRESSING", ""), dubbing_tasks.MAX_POLLS)],
)
def test_poll_failure_deletes_the_new_version_only(status, attempt):
    dub = _transcoding_dub(version=2, live_version=1)
    s3, delete_prefix, _, _ = _poll(dub, status, attempt=attempt)
    assert dub.status == DubbedVideo.Status.FAILED
    folder = f"media/dubbed-videos/{dub.dubbed_edx_video_id}"
    delete_prefix.assert_called_once_with(s3, "bucket", f"{folder}/2/")


@pytest.mark.django_db
def test_poll_publish_error_fails_and_deletes_only_the_new_version():
    dub = _transcoding_dub(version=1)
    s3, delete_prefix, _, _ = _poll(
        dub, ("COMPLETE", ""), publish=RuntimeError("val down")
    )
    assert dub.status == DubbedVideo.Status.FAILED
    assert "val down" in dub.error
    folder = f"media/dubbed-videos/{dub.dubbed_edx_video_id}"
    delete_prefix.assert_called_once_with(s3, "bucket", f"{folder}/1/")


@pytest.mark.django_db
@pytest.mark.parametrize("exists", [False, True])
@override_settings(COURSE_DUBBING={"public_base_url": "https://lms.test"})
def test_publish_dub_to_val_creates_then_updates(exists):
    dub = DubbedVideo.objects.create(
        source_edx_video_id="src-1",
        language="zh-Hans",
        status=DubbedVideo.Status.TRANSCODING,
        version=3,
        dubbed_transcript="1\n00:00:00,000 --> 00:00:01,000\n你好\n",
    )
    with (
        mock.patch(
            "edxval.api.get_video_info",
            return_value={"client_video_id": "Intro", "duration": 9.0},
        ),
        mock.patch("edxval.api.is_video_available", return_value=exists),
        mock.patch("edxval.api.create_video") as create,
        mock.patch("edxval.api.update_video") as update,
        mock.patch.object(api, "save_transcript") as save,
    ):
        api.publish_dub_to_val(dub)
    (used, unused) = (update, create) if exists else (create, update)
    unused.assert_not_called()
    data = used.call_args.args[0]
    assert data["courses"] == []
    assert data["edx_video_id"] == dub.dubbed_edx_video_id
    assert data["encoded_videos"][0]["url"] == (
        f"https://lms.test/media/dubbed-videos/{dub.dubbed_edx_video_id}/3/video.m3u8"
    )
    save.assert_called_once()
    dub.refresh_from_db()
    assert (dub.status, dub.live_version) == (DubbedVideo.Status.READY, 3)


@pytest.mark.django_db
def test_course_source_video_ids_maps_swapped_blocks_back():
    dub = DubbedVideo.objects.create(source_edx_video_id="src-1", language="zh-Hans")
    blocks = [
        mock.Mock(edx_video_id=dub.dubbed_edx_video_id),
        mock.Mock(edx_video_id="src-2"),
        mock.Mock(edx_video_id="src-1"),
        mock.Mock(edx_video_id=""),
    ]
    with mock.patch.object(api, "_video_blocks", return_value=blocks):
        assert api.course_source_video_ids(COURSE) == ["src-1", "src-2"]


# --- stuck dubs and transient errors ------------------------------------------


@pytest.mark.django_db
def test_claim_refreshes_updated_at_so_a_queued_dub_is_not_stuck(tmp_path):
    dub = DubbedVideo.objects.create(source_edx_video_id="src-1", language="zh-Hans")
    two_hours_ago = timezone.now() - dt.timedelta(hours=2)
    DubbedVideo.objects.filter(pk=dub.pk).update(updated_at=two_hours_ago)
    with (
        mock.patch.object(dubbing_tasks, "get_transcript", return_value=None),
        mock.patch("edxval.api.get_video_info"),
        mock.patch.object(
            dubbing_tasks.tempfile, "gettempdir", return_value=str(tmp_path)
        ),
        # Stop right after the claim, as a live worker would still be speaking.
        mock.patch.object(dubbing_tasks, "_fail"),
    ):
        dubbing_tasks.dub_video_task.apply(args=[dub.pk])
    dub.refresh_from_db()
    assert dub.status == DubbedVideo.Status.SPEAKING
    assert dub.updated_at > two_hours_ago
    assert api.requeue_stuck_or_failed(dub) == "in_progress"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("status", "age_minutes", "expected"),
    [
        (DubbedVideo.Status.TRANSCODING, 0, "resumed_polling"),
        (DubbedVideo.Status.SPEAKING, 5, "in_progress"),
        (DubbedVideo.Status.SPEAKING, 120, "queued"),
        (DubbedVideo.Status.FAILED, 0, "queued"),
    ],
)
def test_requeue_stuck_or_failed(status, age_minutes, expected):
    dub = DubbedVideo.objects.create(
        source_edx_video_id="src-1", language="zh-Hans", status=status
    )
    DubbedVideo.objects.filter(pk=dub.pk).update(
        updated_at=timezone.now() - dt.timedelta(minutes=age_minutes)
    )
    dub.refresh_from_db()
    with (
        mock.patch.object(api, "resume_polling") as resume,
        mock.patch.object(api, "queue_dub") as queue,
    ):
        assert api.requeue_stuck_or_failed(dub) == expected
    assert resume.called == (expected == "resumed_polling")
    assert queue.called == (expected == "queued")


def _client_error(code, http_status):
    return ClientError(
        {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": http_status}},
        "GetJob",
    )


@pytest.mark.parametrize(
    ("error", "transient"),
    [
        (_client_error("ThrottlingException", 400), True),
        (_client_error("InternalServerError", 500), True),
        (EndpointConnectionError(endpoint_url="https://mc"), True),
        (_client_error("AccessDeniedException", 403), False),
        (NoCredentialsError(), False),
    ],
)
def test_transient_mediaconvert_errors(error, transient):
    assert dubbing_tasks._transient(error) is transient  # noqa: SLF001


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_ffmpeg_errors_carry_stderr():
    with pytest.raises(audio_mod.AudioError, match="Invalid data"):
        audio_mod.decode(b"not audio at all")


@pytest.mark.django_db(transaction=True)
@mock.patch.object(api, "course_source_video_ids", return_value=["v1"])
@mock.patch.object(api, "check_dubbable", return_value="zh-Hans")
@mock.patch.object(api, "get_transcript", return_value=b"one")
def test_queue_failure_marks_the_dub_failed(mock_transcript, mock_check, mock_ids):
    with mock.patch.object(
        dubbing_tasks.dub_video_task, "apply_async", side_effect=OSError("broker")
    ):
        counts = api.queue_course_dubs(COURSE)
    assert counts == Counter(queue_failed=1)
    dub = DubbedVideo.objects.get(source_edx_video_id="v1")
    assert dub.status == DubbedVideo.Status.FAILED
    assert "Could not queue" in dub.error
    assert mock_transcript.called
    assert mock_check.called
    assert mock_ids.called


def test_subtitles_only_keeps_finished_transcripts_when_a_task_fails(tmp_path):
    from django.core.management.base import CommandError  # noqa: PLC0415
    from ol_openedx_course_translations.management.commands import (  # noqa: PLC0415
        translate_course,
    )

    command = translate_course.Command()
    srt_text = b"1\n00:00:00,000 --> 00:00:01,000\nHi.\n"

    def fake_wait():
        # The first video translated, then the batch failed.
        (tmp_path / "video0-zh-Hans.srt").write_bytes(b"done")
        msg = "batch failed"
        raise CommandError(msg)

    with (
        mock.patch.object(
            translate_course, "course_source_video_ids", return_value=["a", "b"]
        ),
        mock.patch.object(translate_course, "get_transcript", return_value=srt_text),
        mock.patch.object(
            translate_course.tempfile, "mkdtemp", return_value=str(tmp_path)
        ),
        mock.patch.object(command, "_add_file_translation_tasks"),
        mock.patch.object(command, "_wait_and_report_tasks", side_effect=fake_wait),
        mock.patch.object(translate_course, "save_transcript") as save,
        pytest.raises(CommandError),
    ):
        command._translate_subtitles_only(COURSE, "en", "zh_HANS", tmp_path)  # noqa: SLF001
    save.assert_called_once_with("a", "zh-Hans", b"done")


@pytest.mark.django_db
@override_settings(COURSE_DUBBING=DUB_SETTINGS)
def test_source_problem_fails_before_any_tts(tmp_path):
    dub = DubbedVideo.objects.create(source_edx_video_id="src-1", language="zh-Hans")
    transcript = "1\n00:00:00,000 --> 00:00:02,000\n你好。\n".encode()
    with (
        mock.patch.object(dubbing_tasks, "get_transcript", return_value=transcript),
        mock.patch("edxval.api.get_video_info", return_value={"duration": 10.0}),
        mock.patch.object(
            dubbing_tasks,
            "_resolve_source",
            side_effect=api.DubbingError("no source"),
        ),
        mock.patch.object(dubbing_tasks.tts, "speak") as speak,
        mock.patch.object(
            dubbing_tasks.tempfile, "gettempdir", return_value=str(tmp_path)
        ),
        mock.patch.object(dubbing_tasks.aws, "s3_client") as s3,
    ):
        dubbing_tasks.dub_video_task.apply(args=[dub.pk])
    s3.return_value.delete_object.assert_called_once()
    dub.refresh_from_db()
    assert dub.status == DubbedVideo.Status.FAILED
    speak.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("method", "target"),
    [("_reswap_dubs", "swap_course"), ("_queue_dubs", "queue_course_dubs")],
)
def test_dubbing_errors_after_translation_only_warn(method, target):
    from ol_openedx_course_translations.management.commands import (  # noqa: PLC0415
        translate_course,
    )

    _swap_row()
    command = translate_course.Command()
    command.stdout = mock.Mock()
    with mock.patch.object(translate_course, target, side_effect=RuntimeError("x")):
        getattr(command, method)(COURSE, "zh_HANS")
    assert "failed" in str(command.stdout.write.call_args) or "not queued" in str(
        command.stdout.write.call_args
    )


def test_build_track_places_speech_and_reports_overrun(tmp_path):
    rate, width = audio_mod.SAMPLE_RATE, audio_mod.BYTES_PER_SAMPLE
    clip = b"\x01\x00" * rate  # one second
    with mock.patch.object(audio_mod, "_ffmpeg") as ffmpeg:
        # 2 s of silence; the clip starts at 1.5 s, so 0.5 s is cut.
        overrun = audio_mod.build_track([(1.5, clip)], 2.0, tmp_path / "t.wav")
    track = ffmpeg.call_args.args[1]
    assert len(track) == 2 * rate * width
    start = int(1.5 * rate) * width
    assert track[start - width : start] == b"\0\0"
    assert track[start:] == clip[: len(track) - start]
    assert overrun == pytest.approx(0.5)


@pytest.mark.django_db
@override_settings(COURSE_DUBBING=DUB_SETTINGS)
def test_empty_transcript_fails_before_any_cost(tmp_path):
    dub = DubbedVideo.objects.create(source_edx_video_id="src-1", language="zh-Hans")
    with (
        mock.patch.object(dubbing_tasks, "get_transcript", return_value=b""),
        mock.patch("edxval.api.get_video_info", return_value={"duration": 10.0}),
        mock.patch.object(dubbing_tasks, "_resolve_source") as resolve,
        mock.patch.object(dubbing_tasks.tts, "speak") as speak,
        mock.patch.object(
            dubbing_tasks.tempfile, "gettempdir", return_value=str(tmp_path)
        ),
    ):
        dubbing_tasks.dub_video_task.apply(args=[dub.pk])
    dub.refresh_from_db()
    assert dub.status == DubbedVideo.Status.FAILED
    resolve.assert_not_called()
    speak.assert_not_called()


def test_subtitles_only_fails_when_a_val_save_fails(tmp_path):
    from django.core.management.base import CommandError  # noqa: PLC0415
    from ol_openedx_course_translations.management.commands import (  # noqa: PLC0415
        translate_course,
    )

    command = translate_course.Command()
    command.stdout = mock.Mock()
    srt_text = b"1\n00:00:00,000 --> 00:00:01,000\nHi.\n"

    def fake_wait():
        (tmp_path / "video0-zh-Hans.srt").write_bytes(b"done")

    with (
        mock.patch.object(
            translate_course, "course_source_video_ids", return_value=["a"]
        ),
        mock.patch.object(translate_course, "get_transcript", return_value=srt_text),
        mock.patch.object(
            translate_course.tempfile, "mkdtemp", return_value=str(tmp_path)
        ),
        mock.patch.object(command, "_add_file_translation_tasks"),
        mock.patch.object(command, "_wait_and_report_tasks", side_effect=fake_wait),
        mock.patch.object(
            translate_course, "save_transcript", side_effect=RuntimeError("val")
        ),
        pytest.raises(CommandError, match="not saved") as error,
    ):
        command._translate_subtitles_only(COURSE, "en", "zh_HANS", tmp_path)  # noqa: SLF001
    # The paid translation is kept, and the error says where.
    assert (tmp_path / "video0-zh-Hans.srt").read_bytes() == b"done"
    assert "video0-zh-Hans.srt" in str(error.value)


@pytest.mark.django_db
@mock.patch.object(api, "course_source_video_ids", return_value=["v1", "v2"])
@mock.patch.object(api, "check_dubbable", return_value="zh-Hans")
@mock.patch.object(api, "get_transcript", return_value=b"one")
def test_force_requeue_error_does_not_stop_the_course(
    mock_transcript, mock_check, mock_ids
):
    DubbedVideo.objects.create(
        source_edx_video_id="v1",
        language="zh-Hans",
        status=DubbedVideo.Status.TRANSCODING,
    )
    with (
        mock.patch.object(api, "resume_polling", side_effect=ConnectionError),
        mock.patch.object(api, "queue_dub") as queue,
    ):
        counts = api.queue_course_dubs(COURSE, force=True)
    assert counts == Counter(queue_failed=1, queued=1)
    queue.assert_called_once()
    v1 = DubbedVideo.objects.get(source_edx_video_id="v1")
    assert v1.status == DubbedVideo.Status.TRANSCODING
    assert mock_transcript.called
    assert mock_check.called
    assert mock_ids.called


@pytest.mark.django_db
def test_poll_publish_error_keeps_files_another_chain_published():
    dub = _transcoding_dub(version=1)

    def publish_elsewhere(_dub):
        # A parallel poll chain made version 1 live before this one failed.
        DubbedVideo.objects.filter(pk=_dub.pk).update(live_version=1)
        msg = "late failure"
        raise RuntimeError(msg)

    _, delete_prefix, _, _ = _poll(dub, ("COMPLETE", ""), publish=publish_elsewhere)
    delete_prefix.assert_not_called()


@pytest.mark.django_db
def test_swap_leaves_a_block_with_other_draft_edits_unpublished():
    block = _Block("src-1", COURSE.make_usage_key("video", "draft"))
    DubbedVideo.objects.create(
        source_edx_video_id="src-1", language="zh-Hans", live_version=1
    )
    store = mock.MagicMock()
    store.has_published_version.return_value = True
    store.has_changes.return_value = True  # someone else's unpublished edit
    with (
        mock.patch("xmodule.modulestore.django.modulestore", return_value=store),
        mock.patch.object(api, "_video_blocks", return_value=[block]),
        mock.patch.object(api, "_enable_hls", return_value=False),
        mock.patch("edxval.models.Video.objects.get"),
        mock.patch("edxval.models.CourseVideo.objects.get_or_create"),
    ):
        counts = api.swap_course(COURSE, language="zh_HANS")
    assert counts == Counter(swapped=1, left_unpublished=1)
    store.update_item.assert_called_once()
    store.publish.assert_not_called()


def test_only_content_queues_no_subtitle_tasks(tmp_path):
    from ol_openedx_course_translations.management.commands import (  # noqa: PLC0415
        translate_course,
    )

    (tmp_path / "page.html").write_text("<p>Hi</p>")
    (tmp_path / "video-en.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nHi.\n")
    command = translate_course.Command()
    command.only = translate_course.ONLY_CONTENT
    command._add_file_translation_tasks(tmp_path, "en", "zh_HANS")  # noqa: SLF001
    assert [Path(path).name for _, path, _ in command.tasks] == ["page.html"]


@pytest.mark.django_db
def test_poll_keeps_polling_through_throttling():
    dub = _transcoding_dub(version=2, live_version=1)
    _, delete_prefix, _, requeue = _poll(dub, _client_error("ThrottlingException", 400))
    assert requeue.call_args.kwargs["args"] == [dub.pk, 2]
    assert dub.status == DubbedVideo.Status.TRANSCODING
    delete_prefix.assert_not_called()


@pytest.mark.django_db
def test_poll_keeps_polling_through_access_denied_and_shows_it():
    # ListJobs takes no job id: the error is about IAM, and the job may still
    # be running, so its files must not be deleted.
    dub = _transcoding_dub(version=2, live_version=1)
    _, delete_prefix, _, requeue = _poll(dub, _client_error("AccessDenied", 403))
    assert requeue.call_args.kwargs["args"] == [dub.pk, 2]
    assert dub.status == DubbedVideo.Status.TRANSCODING
    assert "AccessDenied" in dub.error
    delete_prefix.assert_not_called()


@override_settings(COURSE_DUBBING=DUB_SETTINGS)
@pytest.mark.parametrize(
    ("need_voice", "language", "expected"),
    [(True, "ur", "No TTS voice"), (False, "ur", None), (True, "zh-Hans", None)],
)
def test_admin_precheck(need_voice, language, expected):
    from ol_openedx_course_translations import admin as plugin_admin  # noqa: PLC0415

    with (
        mock.patch.object(api, "course_language", return_value=language),
        mock.patch.object(plugin_admin, "course_language", return_value=language),
    ):
        problem = plugin_admin._dubbing_problem(COURSE, need_voice=need_voice)  # noqa: SLF001
    if expected is None:
        assert problem is None
    else:
        assert expected in problem


@pytest.mark.django_db
def test_dub_task_does_nothing_unless_it_claims_a_pending_dub(tmp_path):
    dub = DubbedVideo.objects.create(
        source_edx_video_id="src-1",
        language="zh-Hans",
        status=DubbedVideo.Status.SPEAKING,  # another worker has it
    )
    with (
        mock.patch.object(dubbing_tasks, "get_transcript") as transcript,
        mock.patch.object(dubbing_tasks.tts, "speak") as speak,
        mock.patch.object(
            dubbing_tasks.tempfile, "gettempdir", return_value=str(tmp_path)
        ),
    ):
        dubbing_tasks.dub_video_task.apply(args=[dub.pk])
    transcript.assert_not_called()
    speak.assert_not_called()


@pytest.mark.django_db
def test_tts_clips_are_cached_only_after_they_decode(tmp_path):
    dub = DubbedVideo(source_edx_video_id="src-1", language="zh-Hans")
    conf = dubbing_conf.DEFAULTS
    with (
        mock.patch.object(
            dubbing_tasks.tempfile, "gettempdir", return_value=str(tmp_path)
        ),
        mock.patch.object(dubbing_tasks.tts, "speak", return_value=b"mp3") as speak,
    ):
        with (
            mock.patch.object(
                dubbing_tasks.audio, "decode", side_effect=audio_mod.AudioError("x")
            ),
            pytest.raises(audio_mod.AudioError),
        ):
            dubbing_tasks._speak_all(["a"], "v", dub, conf)  # noqa: SLF001
        with mock.patch.object(dubbing_tasks.audio, "decode", return_value=b"pcm"):
            dubbing_tasks._speak_all(["a", "b"], "v", dub, conf)  # noqa: SLF001
            dubbing_tasks._speak_all(["a", "b"], "v", dub, conf)  # noqa: SLF001
    # 1 failed decode + 2 new clips; the second pass is served from the cache.
    assert speak.call_count == 3  # noqa: PLR2004


# --- final review round ---------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("redelivered", "silent_minutes", "claims"),
    [
        (False, 30, False),  # a duplicate message, not a redelivery
        (True, 1, "retry"),  # fresh heartbeat: retry once it could be stale
        (True, 30, True),  # redelivered after the worker died
    ],
)
def test_redelivered_task_takes_over_a_silent_speaking_dub(
    tmp_path, redelivered, silent_minutes, claims
):
    dub = DubbedVideo.objects.create(
        source_edx_video_id="src-1",
        language="zh-Hans",
        status=DubbedVideo.Status.SPEAKING,
    )
    DubbedVideo.objects.filter(pk=dub.pk).update(
        updated_at=timezone.now() - dt.timedelta(minutes=silent_minutes)
    )
    task = dubbing_tasks.dub_video_task
    task.push_request(delivery_info={"redelivered": redelivered})
    try:
        with (
            mock.patch.object(
                dubbing_tasks, "get_transcript", return_value=None
            ) as get,
            mock.patch.object(
                dubbing_tasks.tempfile, "gettempdir", return_value=str(tmp_path)
            ),
            override_settings(COURSE_DUBBING=DUB_SETTINGS),
        ):
            if claims == "retry":
                with (
                    mock.patch.object(task, "retry", side_effect=Retry()) as retry,
                    pytest.raises(Retry),
                ):
                    task.run(dub.pk)
                assert retry.call_args.kwargs["kwargs"] == {"takeover": True}
            else:
                task.run(dub.pk)
    finally:
        task.pop_request()
    assert get.called is (claims is True)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("dubbing", "key", "missing"),
    [
        ({}, "test-key", "storage_bucket"),
        (DUB_SETTINGS, "", "COURSE_DUBBING_OPENROUTER_API_KEY"),
    ],
)
def test_missing_settings_fail_before_any_cost(dubbing, key, missing):
    dub = DubbedVideo.objects.create(source_edx_video_id="src-1", language="zh-Hans")
    with (
        override_settings(
            COURSE_DUBBING=dubbing, COURSE_DUBBING_OPENROUTER_API_KEY=key
        ),
        mock.patch.object(dubbing_tasks, "get_transcript") as get,
    ):
        dubbing_tasks.dub_video_task.apply(args=[dub.pk])
    dub.refresh_from_db()
    assert dub.status == DubbedVideo.Status.FAILED
    assert missing in dub.error
    get.assert_not_called()


def test_groups_cut_at_long_pauses_and_size_limits():
    paused = [timing.Cue(0, 1, "first part"), timing.Cue(30, 31, "after pause。")]
    assert [len(g) for g in timing.group_sentences(paused)] == [1, 1]
    unpunctuated = [timing.Cue(i, i + 1, "word") for i in range(20)]
    sizes = [len(g) for g in timing.group_sentences(unpunctuated)]
    assert sizes == [8, 8, 4]


def test_acronyms_are_spoken_but_speaker_labels_are_not():
    assert timing.spoken_text(["AI：它改变了一切。"]) == "AI：它改变了一切。"  # noqa: RUF001
    assert timing.spoken_text(["INSTRUCTOR: Hello."]) == "Hello."


@pytest.mark.django_db
def test_label_only_sentence_is_silent_not_sent_to_tts(tmp_path):
    dub = DubbedVideo(source_edx_video_id="src-1", language="zh-Hans")
    with (
        mock.patch.object(
            dubbing_tasks.tempfile, "gettempdir", return_value=str(tmp_path)
        ),
        mock.patch.object(dubbing_tasks.tts, "speak") as speak,
    ):
        pcms = dubbing_tasks._speak_all([""], "v", dub, dubbing_conf.DEFAULTS)  # noqa: SLF001
    assert pcms == [b""]
    speak.assert_not_called()


@pytest.mark.django_db
def test_poll_error_keeps_files_another_chain_published():
    dub = _transcoding_dub(version=2, live_version=2)
    _, delete_prefix, _, _ = _poll(dub, _client_error("AccessDenied", 403))
    delete_prefix.assert_not_called()
    assert dub.status == DubbedVideo.Status.TRANSCODING


@pytest.mark.django_db
def test_poll_ignores_a_dub_that_is_no_longer_transcoding():
    dub = DubbedVideo.objects.create(
        source_edx_video_id="src-1",
        language="zh-Hans",
        status=DubbedVideo.Status.READY,
        mediaconvert_job_id="job-1",
    )
    with mock.patch.object(dubbing_tasks.aws, "job_status") as status:
        dubbing_tasks.poll_dub_job.apply(args=[dub.pk])
    status.assert_not_called()


@pytest.mark.django_db
def test_queue_dub_never_resets_a_claimed_dub():
    dub = DubbedVideo.objects.create(source_edx_video_id="src-1", language="zh-Hans")
    stale = DubbedVideo.objects.get(pk=dub.pk)
    # A worker claims it after `stale` was read.
    DubbedVideo.objects.filter(pk=dub.pk).update(
        status=DubbedVideo.Status.SPEAKING, updated_at=timezone.now()
    )
    with mock.patch.object(dubbing_tasks.dub_video_task, "apply_async") as queued:
        assert api.queue_dub(stale) is False
    queued.assert_not_called()
    dub.refresh_from_db()
    assert dub.status == DubbedVideo.Status.SPEAKING


def test_delete_prefix_logs_keys_s3_refused(caplog):
    s3 = mock.Mock()
    s3.get_paginator.return_value.paginate.return_value = [{"Contents": [{"Key": "a"}]}]
    s3.delete_objects.return_value = {"Errors": [{"Key": "a", "Code": "AccessDenied"}]}
    aws.delete_prefix(s3, "bucket", "p/")
    assert "AccessDenied" in caplog.text


@pytest.mark.django_db
def test_undo_skips_a_block_changed_since_the_swap():
    usage = COURSE.make_usage_key("video", "moved")
    block = _Block("someone-elses-video", usage)
    dub = DubbedVideo.objects.create(
        source_edx_video_id="src-1", language="zh-Hans", live_version=1
    )
    DubbedVideoSwap.objects.create(
        course_id=COURSE,
        usage_key=usage,
        dubbed_video=dub,
        old_edx_video_id="src-1",
        old_fields={"html5_sources": []},
    )
    store = mock.MagicMock()
    store.get_item.return_value = block
    with mock.patch("xmodule.modulestore.django.modulestore", return_value=store):
        counts = api.undo_course_swap(COURSE)
    assert counts == Counter(changed_since_swap=1)
    assert block.edx_video_id == "someone-elses-video"
    store.update_item.assert_not_called()
    assert not DubbedVideoSwap.objects.exists()


def test_sentence_batches_cover_every_cue_once():
    provider = llm_providers.OpenAIProvider("key", "gpt-test", srt_batch_size=3)
    cues = [_cue(i, t) for i, t in enumerate(["a.", "b", "c", "d.", "e"], 1)]
    seen = []

    def parse(_response, batch):
        seen.extend(c.index for c in batch)
        return list(batch)

    with (
        mock.patch.object(provider, "_call_llm", return_value=""),
        mock.patch.object(provider, "_parse_structured_response", side_effect=parse),
        mock.patch.object(provider, "detect_blank_cues", return_value=[]),
    ):
        result = provider._translate_subtitle_list(cues, "zh_HANS")  # noqa: SLF001
    assert seen == [1, 2, 3, 4, 5]
    assert [c.index for c in result] == [1, 2, 3, 4, 5]


def test_groups_cut_at_the_character_limit():
    cues = [timing.Cue(i, i + 1, "x" * 150) for i in range(4)]
    assert [len(g) for g in timing.group_sentences(cues)] == [3, 1]


@pytest.mark.parametrize(
    ("line", "spoken"),
    [
        ("GPU: fast.", "GPU: fast."),
        ("AI ML: models.", "AI ML: models."),  # spaces are not letters
        ("U.S.A: home.", "U.S.A: home."),
        ("SPEAKER 1: Hi.", "Hi."),
        ("Hello [MUSIC] there.", "Hello there."),
        ("【笑声】好的。", "好的。"),
    ],
)
def test_spoken_text_labels_and_sound_tags(line, spoken):
    assert timing.spoken_text([line]) == spoken


def test_a_silent_label_cue_stays_on_screen():
    groups = [[timing.Cue(0, 2, "INSTRUCTOR:")], [timing.Cue(2, 4, "你好。")]]
    plan = timing.plan_dub(groups, [0.0, 2.0], min_speed=0.8, max_speed=1.3)
    assert (plan.cues[0].start, plan.cues[0].end) == (0, 2)
    assert "INSTRUCTOR:" in timing.render_srt(plan.cues)


@pytest.mark.django_db
def test_gave_up_poll_keeps_published_files():
    dub = _transcoding_dub(version=2, live_version=2)
    _, delete_prefix, _, _ = _poll(
        dub, ("PROGRESSING", ""), attempt=dubbing_tasks.MAX_POLLS
    )
    delete_prefix.assert_not_called()


@pytest.mark.django_db
def test_a_poll_that_cannot_be_queued_is_reported_on_the_dub():
    dub = _transcoding_dub(version=1)
    with mock.patch.object(
        dubbing_tasks.poll_dub_job, "apply_async", side_effect=ConnectionError
    ):
        dubbing_tasks._queue_poll(dub, 2, {"poll_queue": "q", "poll_seconds": 1})  # noqa: SLF001
    dub.refresh_from_db()
    assert dub.status == DubbedVideo.Status.TRANSCODING
    assert "Re-dub" in dub.error


@pytest.mark.django_db
@mock.patch.object(api, "course_source_video_ids", return_value=["bad", "good"])
@mock.patch.object(api, "check_dubbable", return_value="zh-Hans")
def test_a_val_read_error_does_not_stop_the_course(mock_check, mock_ids):
    def transcript(video_id, _language):
        if video_id == "bad":
            msg = "VAL down"
            raise RuntimeError(msg)
        return b"one"

    with (
        mock.patch.object(api, "get_transcript", side_effect=transcript),
        mock.patch.object(api, "queue_dub", return_value=True),
    ):
        counts = api.queue_course_dubs(COURSE)
    assert counts == Counter(queue_failed=1, queued=1)
    assert mock_check.called
    assert mock_ids.called


# --- third review round ----------------------------------------------------


def test_a_silent_cue_after_late_speech_is_not_dropped():
    groups = [
        [timing.Cue(0, 2, "第一句话很长很长。")],
        [timing.Cue(2, 3, "[音乐]")],
        [timing.Cue(3, 5, "第二句。")],
    ]
    plan = timing.plan_dub(groups, [5.0, 0.0, 5.0], min_speed=0.8, max_speed=1.3)
    assert timing.render_srt(plan.cues).count("-->") == 3  # noqa: PLR2004
    tag = plan.cues[1]
    assert tag.end - tag.start >= timing.MIN_SILENT_CUE_S


@pytest.mark.parametrize(
    ("line", "spoken"),
    [
        ("[掌声] 讲师：大家好。", "大家好。"),  # noqa: RUF001
        ("区间 [0, 1] 上的概率", "区间 [0, 1] 上的概率"),
        ("a[i] is b.", "a[i] is b."),
        ("[MUSIC] Hello.", "Hello."),
    ],
)
def test_sound_tags_only_strip_tags(line, spoken):
    assert timing.spoken_text([line]) == spoken


@pytest.mark.django_db
def test_swap_keeps_undo_data_when_publish_fails():
    usage = COURSE.make_usage_key("video", "pubfail")
    block = _Block("src-1", usage)
    DubbedVideo.objects.create(
        source_edx_video_id="src-1", language="zh-Hans", live_version=1
    )
    store = mock.MagicMock()
    store.has_published_version.return_value = True
    store.has_changes.return_value = False
    store.publish.side_effect = RuntimeError("publish failed")
    with (
        mock.patch("xmodule.modulestore.django.modulestore", return_value=store),
        mock.patch.object(api, "_video_blocks", return_value=[block]),
        mock.patch("edxval.models.Video.objects.get"),
        mock.patch("edxval.models.CourseVideo.objects.get_or_create"),
        pytest.raises(RuntimeError),
    ):
        api.swap_course(COURSE, language="zh_HANS")
    swap = DubbedVideoSwap.objects.get(usage_key=usage)
    assert swap.old_edx_video_id == "src-1"
    assert swap.old_fields["youtube_id_1_0"] == "abc123"


@pytest.mark.django_db
@override_settings(COURSE_DUBBING=DUB_SETTINGS)
def test_an_error_after_submit_keeps_polling_the_job(tmp_path):
    from django.db import OperationalError  # noqa: PLC0415

    dub = DubbedVideo.objects.create(source_edx_video_id="src-1", language="zh-Hans")
    real_record = dubbing_tasks._record_job  # noqa: SLF001
    calls = []

    def record_failing_once(*args):
        calls.append(1)
        if len(calls) == 1:
            msg = "Lock wait timeout exceeded"
            raise OperationalError(msg)
        real_record(*args)

    transcript = "1\n00:00:00,000 --> 00:00:02,000\n你好。\n".encode()
    with (
        mock.patch.object(dubbing_tasks, "get_transcript", return_value=transcript),
        mock.patch("edxval.api.get_video_info", return_value={"duration": 10.0}),
        mock.patch.object(
            dubbing_tasks, "_resolve_source", return_value=("m", "desktop_mp4")
        ),
        mock.patch.object(dubbing_tasks.tts, "speak", return_value=b"mp3"),
        mock.patch.object(dubbing_tasks.audio, "decode", return_value=b"\0" * 48000),
        mock.patch.object(dubbing_tasks.audio, "stretch", side_effect=lambda p, _: p),
        mock.patch.object(dubbing_tasks.audio, "build_track", return_value=0.0),
        mock.patch.object(
            dubbing_tasks.tempfile, "gettempdir", return_value=str(tmp_path)
        ),
        mock.patch.object(dubbing_tasks.aws, "s3_client") as s3,
        mock.patch.object(dubbing_tasks.aws, "mediaconvert_client"),
        mock.patch.object(dubbing_tasks.aws, "submit_job", return_value="job-1"),
        mock.patch.object(
            dubbing_tasks, "_record_job", side_effect=record_failing_once
        ),
        mock.patch.object(dubbing_tasks.poll_dub_job, "apply_async") as poll,
    ):
        dubbing_tasks.dub_video_task.apply(args=[dub.pk])
    dub.refresh_from_db()
    # The submitted job reads the uploaded track: keep it and poll the job,
    # with everything publishing needs saved.
    assert dub.status == DubbedVideo.Status.TRANSCODING
    assert dub.mediaconvert_job_id == "job-1"
    assert "你好" in dub.dubbed_transcript
    assert dub.srt_sha256 == api.transcript_sha256(transcript)
    s3.return_value.delete_object.assert_not_called()
    poll.assert_called_once()


@pytest.mark.django_db
def test_an_unexpected_poll_error_is_recorded_on_the_dub():
    dub = _transcoding_dub(version=1)
    with mock.patch.object(dubbing_tasks, "_check_job", side_effect=RuntimeError("db")):
        dubbing_tasks.poll_dub_job.apply(args=[dub.pk])
    dub.refresh_from_db()
    assert dub.status == DubbedVideo.Status.TRANSCODING
    assert "Re-dub" in dub.error


def test_submit_job_is_idempotent_per_version():
    client = mock.Mock()
    client.create_job.return_value = {"Job": {"Id": "j"}}
    aws.submit_job(
        client,
        queue_arn="q",
        role_arn="r",
        settings={},
        metadata={},
        request_token="dub-x-1",  # noqa: S106
    )
    assert client.create_job.call_args.kwargs["ClientRequestToken"] == "dub-x-1"


@pytest.mark.django_db
def test_new_tts_clips_refresh_the_heartbeat(tmp_path):
    dub = DubbedVideo.objects.create(source_edx_video_id="src-1", language="zh-Hans")
    old = timezone.now() - dt.timedelta(hours=1)
    DubbedVideo.objects.filter(pk=dub.pk).update(updated_at=old)
    with (
        mock.patch.object(
            dubbing_tasks.tempfile, "gettempdir", return_value=str(tmp_path)
        ),
        mock.patch.object(dubbing_tasks.tts, "speak", return_value=b"mp3"),
        mock.patch.object(dubbing_tasks.audio, "decode", return_value=b"pcm"),
    ):
        dubbing_tasks._speak_all(["a"], "v", dub, dubbing_conf.DEFAULTS)  # noqa: SLF001
    dub.refresh_from_db()
    assert dub.updated_at > old
    assert not list(tmp_path.rglob("*.part"))


def test_speech_after_a_leading_sound_tag_keeps_its_own_time():
    cues = [timing.Cue(0, 8, "[音乐]"), timing.Cue(8, 11, "欢迎来到这门课。")]
    groups = timing.group_sentences(cues)
    assert [[c.text for c in g] for g in groups] == [["[音乐]"], ["欢迎来到这门课。"]]
    plan = timing.plan_dub(groups, [0.0, 2.0], min_speed=0.8, max_speed=1.3)
    assert plan.placements[1][0] == 8  # noqa: PLR2004


@pytest.mark.django_db
@override_settings(COURSE_DUBBING=DUB_SETTINGS)
def test_the_version_is_claimed_before_the_job_is_created(tmp_path):
    dub = DubbedVideo.objects.create(source_edx_video_id="src-1", language="zh-Hans")
    transcript = "1\n00:00:00,000 --> 00:00:02,000\n你好。\n".encode()
    seen = {}

    def submit(*_, **__):
        seen["version"] = DubbedVideo.objects.get(pk=dub.pk).version
        msg = "worker died"
        raise RuntimeError(msg)

    with (
        mock.patch.object(dubbing_tasks, "get_transcript", return_value=transcript),
        mock.patch("edxval.api.get_video_info", return_value={"duration": 10.0}),
        mock.patch.object(
            dubbing_tasks, "_resolve_source", return_value=("m", "desktop_mp4")
        ),
        mock.patch.object(dubbing_tasks.tts, "speak", return_value=b"mp3"),
        mock.patch.object(dubbing_tasks.audio, "decode", return_value=b"\0" * 48000),
        mock.patch.object(dubbing_tasks.audio, "stretch", side_effect=lambda p, _: p),
        mock.patch.object(dubbing_tasks.audio, "build_track", return_value=0.0),
        mock.patch.object(
            dubbing_tasks.tempfile, "gettempdir", return_value=str(tmp_path)
        ),
        mock.patch.object(dubbing_tasks.aws, "s3_client"),
        mock.patch.object(dubbing_tasks.aws, "mediaconvert_client"),
        mock.patch.object(dubbing_tasks.aws, "submit_job", side_effect=submit),
    ):
        dubbing_tasks.dub_video_task.apply(args=[dub.pk])
    assert seen["version"] == 1
    dub.refresh_from_db()
    assert dub.version == 1


# --- fifth review round ----------------------------------------------------


@pytest.mark.django_db
@override_settings(COURSE_DUBBING=DUB_SETTINGS)
def test_a_tags_only_transcript_is_not_dubbed_to_silence(tmp_path):
    dub = DubbedVideo.objects.create(source_edx_video_id="src-1", language="zh-Hans")
    transcript = b"1\n00:00:00,000 --> 00:00:05,000\n[MUSIC]\n"
    with (
        mock.patch.object(dubbing_tasks, "get_transcript", return_value=transcript),
        mock.patch("edxval.api.get_video_info", return_value={"duration": 10.0}),
        mock.patch.object(dubbing_tasks, "_resolve_source") as resolve,
        mock.patch.object(
            dubbing_tasks.tempfile, "gettempdir", return_value=str(tmp_path)
        ),
    ):
        dubbing_tasks.dub_video_task.apply(args=[dub.pk])
    dub.refresh_from_db()
    assert dub.status == DubbedVideo.Status.FAILED
    resolve.assert_not_called()


@pytest.mark.django_db
def test_undo_keeps_its_row_when_the_restore_is_discarded():
    usage = COURSE.make_usage_key("video", "collide")
    dub = DubbedVideo.objects.create(
        source_edx_video_id="src-1", language="zh-Hans", live_version=1
    )
    DubbedVideoSwap.objects.create(
        course_id=COURSE,
        usage_key=usage,
        dubbed_video=dub,
        old_edx_video_id="src-1",
        old_fields={"html5_sources": []},
    )
    on_dub = _Block(dub.dubbed_edx_video_id, usage)
    store = mock.MagicMock()
    store.has_published_version.return_value = True
    store.has_changes.return_value = False
    # The edit is made on one copy; the re-read finds it still on the dub, as
    # when split discards a bulk write that collided with a Studio save.
    store.get_item.side_effect = [
        on_dub,
        _Block(dub.dubbed_edx_video_id, usage),  # draft re-read
        _Block(dub.dubbed_edx_video_id, usage),  # published re-read
    ]
    with mock.patch("xmodule.modulestore.django.modulestore", return_value=store):
        counts = api.undo_course_swap(COURSE)
    assert counts == Counter(restore_lost=1)
    assert DubbedVideoSwap.objects.filter(usage_key=usage).exists()


# --- sixth review round ----------------------------------------------------


def _undo_setup(name):
    usage = COURSE.make_usage_key("video", name)
    dub = DubbedVideo.objects.create(
        source_edx_video_id=f"src-{name}", language="zh-Hans", live_version=1
    )
    DubbedVideoSwap.objects.create(
        course_id=COURSE,
        usage_key=usage,
        dubbed_video=dub,
        old_edx_video_id=f"src-{name}",
        old_fields={"html5_sources": []},
    )
    return usage, dub


@pytest.mark.django_db
def test_undo_keeps_the_row_while_the_published_block_plays_the_dub():
    usage, dub = _undo_setup("draft")
    store = mock.MagicMock()
    store.has_published_version.return_value = True
    store.has_changes.return_value = True  # someone's unpublished edit
    store.get_item.side_effect = [
        _Block(dub.dubbed_edx_video_id, usage),  # undo reads the draft
        _Block("src-draft", usage),  # draft re-read: restored
        _Block(dub.dubbed_edx_video_id, usage),  # published: still the dub
    ]
    with mock.patch("xmodule.modulestore.django.modulestore", return_value=store):
        counts = api.undo_course_swap(COURSE)
    assert counts == Counter(restored=1, left_unpublished=1)
    row = DubbedVideoSwap.objects.get(usage_key=usage)
    assert not row.active  # kept for settling, but no longer swapped


@pytest.mark.django_db
def test_undo_never_prunes_a_row_whose_block_is_on_its_old_video():
    # A swap still running has saved its row but not yet written the block.
    usage, _ = _undo_setup("inflight")
    store = mock.MagicMock()
    store.get_item.return_value = _Block("src-inflight", usage)
    with mock.patch("xmodule.modulestore.django.modulestore", return_value=store):
        counts = api.undo_course_swap(COURSE)
    assert counts == Counter(already_restored=1)
    assert DubbedVideoSwap.objects.filter(usage_key=usage).exists()
    store.update_item.assert_not_called()


# --- seventh review round --------------------------------------------------


def test_a_database_blip_retries_the_poll():
    from django.db import OperationalError  # noqa: PLC0415

    with (
        mock.patch.object(
            dubbing_tasks, "_check_job", side_effect=OperationalError("gone")
        ),
        mock.patch.object(
            dubbing_tasks.poll_dub_job, "retry", side_effect=Retry()
        ) as retry,
        pytest.raises(Retry),
    ):
        dubbing_tasks.poll_dub_job.apply(args=[1, 3], throw=True)
    retry.assert_called_once()


@pytest.mark.django_db
def test_a_database_error_while_publishing_keeps_the_output_and_repolls():
    from django.db import OperationalError  # noqa: PLC0415

    dub = _transcoding_dub(version=2, live_version=1)
    _, delete_prefix, _, requeue = _poll(
        dub, ("COMPLETE", ""), publish=OperationalError("lock wait"), attempt=4
    )
    delete_prefix.assert_not_called()
    assert requeue.call_args.kwargs["args"] == [dub.pk, 5]
    assert dub.status == DubbedVideo.Status.TRANSCODING


# --- optibot review ----------------------------------------------------------


def test_fit_plan_speeds_up_until_speech_fits_the_video():
    groups = [[timing.Cue(0, 10, "a")]]
    conf = {"min_speed": 0.8, "max_speed": 1.3}
    plan = dubbing_tasks._fit_plan(groups, [14.0], 10.0, conf)  # noqa: SLF001
    assert plan.metrics["speech_end_s"] <= 10.0 + dubbing_tasks.OVERRUN_TOLERANCE_S
    assert plan.placements[0][1] > 1.3  # noqa: PLR2004


def _closing_groups(first_end):
    cues = timing.clamp_cues(
        [
            timing.Cue(110, first_end, "第一句。"),
            timing.Cue(119.9, 122.0, "谢谢大家的收看。"),
        ],
        120.0,
    )
    return [[cue] for cue in cues]


def test_fit_plan_starts_a_short_closing_sentence_early():
    conf = {"min_speed": 0.8, "max_speed": 1.3}
    plan = dubbing_tasks._fit_plan(_closing_groups(118), [7.0, 1.2], 120.0, conf)  # noqa: SLF001
    start = plan.placements[-1][0]
    assert 118 <= start < 119.9  # noqa: PLR2004
    assert plan.metrics["speech_end_s"] <= 120.0 + dubbing_tasks.OVERRUN_TOLERANCE_S
    # The retimed subtitle moves with the speech.
    assert plan.cues[-1].start == pytest.approx(start)


def test_fit_plan_still_fails_without_silence_before_the_closing_sentence():
    conf = {"min_speed": 0.8, "max_speed": 1.3}
    with pytest.raises(api.DubbingError, match="past the end"):
        dubbing_tasks._fit_plan(_closing_groups(119.9), [12.0, 1.2], 120.0, conf)  # noqa: SLF001


def test_fit_plan_fails_rather_than_cutting_off_the_end():
    groups = [[timing.Cue(0, 10, "a")]]
    conf = {"min_speed": 0.8, "max_speed": 1.3}
    with pytest.raises(api.DubbingError, match="past the end"):
        dubbing_tasks._fit_plan(groups, [30.0], 10.0, conf)  # noqa: SLF001


@pytest.mark.django_db
def test_publish_does_nothing_once_the_version_was_failed():
    dub = DubbedVideo.objects.create(
        source_edx_video_id="src-1",
        language="zh-Hans",
        status=DubbedVideo.Status.FAILED,
        version=2,
    )
    with (
        mock.patch(
            "edxval.api.get_video_info",
            return_value={"client_video_id": "x", "duration": 1.0},
        ),
        mock.patch("edxval.api.create_video") as create,
    ):
        assert api.publish_dub_to_val(dub) is False
    create.assert_not_called()


@pytest.mark.django_db
def test_fail_version_marks_failed_under_the_row_lock():
    dub = _transcoding_dub(version=2, live_version=1)
    s3 = mock.Mock()
    with mock.patch.object(dubbing_tasks.aws, "delete_prefix") as delete_prefix:
        dubbing_tasks._fail_version(dub, "boom", s3, "bucket")  # noqa: SLF001
    dub.refresh_from_db()
    assert (dub.status, dub.error) == (DubbedVideo.Status.FAILED, "boom")
    delete_prefix.assert_called_once()


def test_srt_task_accepts_the_bcp47_source_suffix(tmp_path):
    from ol_openedx_course_translations import (  # noqa: PLC0415
        tasks as translation_tasks,
    )

    source = tmp_path / "video0-zh-Hans.srt"
    source.write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n")
    provider = mock.Mock()
    with mock.patch.object(
        translation_tasks, "get_translation_provider", return_value=provider
    ):
        result = translation_tasks.translate_file_task.apply(
            args=(str(source), "zh_HANS", "en", "openai", None, "openai", None)
        ).get()
    assert result["status"] == "success"
    provider.translate_document.assert_called_once()


def test_subtitles_running_past_the_video_still_fit():
    cues = timing.clamp_cues(
        [timing.Cue(0, 4, "一句。"), timing.Cue(4, 10.4, "最后一句。")], 10.0
    )
    assert cues[-1].end == 10.0  # noqa: PLR2004
    groups = timing.group_sentences(cues)
    plan = dubbing_tasks._fit_plan(  # noqa: SLF001
        groups, [4.0, 6.3], 10.0, {"min_speed": 0.8, "max_speed": 1.3}
    )
    assert plan.metrics["speech_end_s"] <= 10.0 + dubbing_tasks.OVERRUN_TOLERANCE_S


# --- optibot re-review --------------------------------------------------------


def test_a_delayed_sentence_speeds_up_to_finish_its_slot():
    groups = [[timing.Cue(0, 1, "a")], [timing.Cue(1, 4, "b")]]
    plan = dubbing_tasks._fit_plan(  # noqa: SLF001
        groups, [3.2, 3.0], 4.0, {"min_speed": 0.8, "max_speed": 1.3}
    )
    assert plan.metrics["speech_end_s"] <= 4.0 + dubbing_tasks.OVERRUN_TOLERANCE_S


def test_cues_entirely_after_the_video_are_dropped():
    cues = timing.clamp_cues(
        [timing.Cue(0, 4, "x。"), timing.Cue(10.5, 11, "after。")], 10.0
    )
    assert [c.text for c in cues] == ["x。"]


@pytest.mark.django_db
def test_a_stale_poll_never_fails_a_requeued_dub():
    dub = _transcoding_dub(version=2, live_version=1)
    stale = DubbedVideo.objects.get(pk=dub.pk)
    # Another chain failed it and it was re-queued (version not bumped yet).
    DubbedVideo.objects.filter(pk=dub.pk).update(status=DubbedVideo.Status.PENDING)
    with mock.patch.object(dubbing_tasks.aws, "delete_prefix") as delete_prefix:
        dubbing_tasks._fail_version(stale, "late", mock.Mock(), "bucket")  # noqa: SLF001
    dub.refresh_from_db()
    assert dub.status == DubbedVideo.Status.PENDING
    delete_prefix.assert_not_called()


def test_a_cue_ending_before_it_starts_is_made_zero_length():
    (cue,) = timing.clamp_cues([timing.Cue(5, 3, "bad。")], 10.0)
    assert (cue.start, cue.end) == (5, 5)


# --- OVS original over CloudFront ------------------------------------------


def _head(status):
    response = requests.Response()
    response.status_code = status
    return response


def test_find_original_url_probes_extensions_on_the_cloudfront_host():
    hexkey = "ab" * 16
    urls = [None, f"https://cdn.example/transcoded/{hexkey}/video_custom.mp4"]
    session = mock.Mock()
    session.head.side_effect = [_head(403), _head(200)]
    assert ovs.find_original_url(urls, session) == (
        f"https://cdn.example/{hexkey}/video.mov"
    )
    assert session.head.call_args_list[0].args[0].endswith("/video.mp4")


def test_find_original_url_returns_none_without_an_ovs_url_or_on_errors():
    assert ovs.find_original_url(["https://youtube.com/x", None]) is None
    session = mock.Mock()
    session.head.side_effect = requests.ConnectionError("down")
    urls = [f"https://cdn.example/transcoded/{'ab' * 16}/video__index.m3u8"]
    assert ovs.find_original_url(urls, session) is None


@pytest.mark.parametrize(
    ("original", "expected"),
    [
        ("https://cdn/abc/video.mp4", ("https://cdn/abc/video.mp4", "ovs_original")),
        (None, ("https://cdn/x.mp4", "desktop_mp4")),
    ],
)
def test_resolve_source_prefers_the_original(original, expected):
    urls = {"hls": "h", "desktop_mp4": "https://cdn/x.mp4"}
    with (
        mock.patch("edxval.api.get_urls_for_profiles", return_value=urls),
        mock.patch.object(
            dubbing_tasks.ovs, "find_original_url", return_value=original
        ),
    ):
        assert dubbing_tasks._resolve_source("v") == expected  # noqa: SLF001


# --- optibot review 2 -----------------------------------------------------------


def test_job_status_reads_only_our_queue_with_list_jobs():
    client = mock.Mock()
    client.get_paginator.return_value.paginate.return_value = [
        {"Jobs": [{"Id": "other", "Status": "COMPLETE"}]},
        {"Jobs": [{"Id": "job-1", "Status": "ERROR", "ErrorMessage": "bad"}]},
    ]
    queue_arn = "arn:aws:mediaconvert:us-east-1:1:queues/dubbing"
    assert aws.job_status(client, "job-1", queue_arn) == ("ERROR", "bad")
    client.get_paginator.return_value.paginate.assert_called_once_with(
        Queue="dubbing",
        Order="DESCENDING",
        PaginationConfig={
            "MaxItems": aws.LIST_JOBS_MAX_PAGES * aws.LIST_JOBS_PAGE_SIZE,
            "PageSize": aws.LIST_JOBS_PAGE_SIZE,
        },
    )
    client.get_job.assert_not_called()
    client.get_paginator.return_value.paginate.return_value = []
    assert aws.job_status(client, "gone", queue_arn)[0] == "UNKNOWN"


@pytest.mark.django_db
@pytest.mark.parametrize(("live", "deleted"), [(1, False), (2, True)])
@override_settings(COURSE_DUBBING={"storage_bucket": "bucket"})
def test_delete_dub_version_never_deletes_the_live_version(live, deleted):
    dub = DubbedVideo.objects.create(
        source_edx_video_id="src-1", language="zh-Hans", version=2, live_version=live
    )
    with (
        mock.patch.object(dubbing_tasks.aws, "s3_client"),
        mock.patch.object(dubbing_tasks.aws, "delete_prefix") as delete_prefix,
    ):
        dubbing_tasks.delete_dub_version.apply(args=[dub.pk, 1])
    assert delete_prefix.called is deleted


@pytest.mark.django_db
def test_poll_records_an_error_once_database_retries_run_out():
    from django.db import OperationalError  # noqa: PLC0415

    dub = _transcoding_dub(version=1)
    task = dubbing_tasks.poll_dub_job
    task.push_request(retries=task.max_retries)
    try:
        with mock.patch.object(
            dubbing_tasks, "_check_job", side_effect=OperationalError("gone")
        ):
            task.run(dub.pk, 1)
    finally:
        task.pop_request()
    dub.refresh_from_db()
    assert "database errors" in dub.error


def test_target_course_key_uses_the_last_stats_line():
    log = CourseTranslationLog(
        command_stats="file.srt\nTarget course: course-v1:Evil+X+Y\n"
        "Target course: course-v1:MITx+1+zh"
    )
    assert str(log.target_course_key) == "course-v1:MITx+1+zh"


def _swap_row():
    dub = DubbedVideo.objects.create(
        source_edx_video_id="src-swap", language="zh-Hans", live_version=1
    )
    return DubbedVideoSwap.objects.create(
        course_id=COURSE,
        usage_key=COURSE.make_usage_key("video", "swapped"),
        dubbed_video=dub,
        old_edx_video_id="src-swap",
    )


@pytest.mark.django_db
@pytest.mark.parametrize("swapped", [True, False, "undone"])
def test_reswap_after_import_only_for_runs_still_swapped(swapped):
    from ol_openedx_course_translations.management.commands import (  # noqa: PLC0415
        translate_course,
    )

    if swapped:
        row = _swap_row()
        if swapped == "undone":
            DubbedVideoSwap.objects.filter(pk=row.pk).update(active=False)
    command = translate_course.Command()
    command.stdout = mock.Mock()
    with mock.patch.object(translate_course, "swap_course") as swap:
        swap.return_value = Counter()
        command._reswap_dubs(COURSE, "zh_HANS")  # noqa: SLF001
    assert swap.called is (swapped is True)
    if swapped is True:
        # Only the videos already swapped, so dubs held back stay out.
        assert swap.call_args.kwargs["source_ids"] == [
            row.dubbed_video.source_edx_video_id
        ]


@pytest.mark.django_db
def test_forced_dub_mid_job_flags_a_redub():
    dub = _transcoding_dub(version=1)
    with (
        mock.patch.object(api, "get_transcript", return_value=b"1\nnew"),
        mock.patch.object(api, "resume_polling"),
    ):
        assert (
            api._queue_video_dub(  # noqa: SLF001
                dub.source_edx_video_id, dub.language, force=True
            )
            == "resumed_polling"
        )
    dub.refresh_from_db()
    assert dub.redub_after_job


@pytest.mark.django_db
@pytest.mark.parametrize(("changed", "requeued"), [(True, True), (False, False)])
def test_publish_redubs_only_when_the_transcript_changed(changed, requeued):
    dub = _transcoding_dub(version=1)
    DubbedVideo.objects.filter(pk=dub.pk).update(
        redub_after_job=True, srt_sha256=api.transcript_sha256(b"old")
    )
    with (
        mock.patch.object(
            dubbing_tasks, "get_transcript", return_value=b"new" if changed else b"old"
        ),
        mock.patch.object(dubbing_tasks, "queue_dub") as queue,
    ):
        dubbing_tasks._redub_if_requested(dub)  # noqa: SLF001
    assert queue.called is requeued
    dub.refresh_from_db()
    if not changed:
        assert not dub.redub_after_job


@pytest.mark.django_db
@override_settings(COURSE_DUBBING={"public_base_url": "https://lms.test"})
def test_publish_keeps_a_redub_flag_set_after_the_dub_was_read():
    dub = DubbedVideo.objects.create(
        source_edx_video_id="src-1",
        language="zh-Hans",
        status=DubbedVideo.Status.TRANSCODING,
        version=3,
        dubbed_transcript="1\n00:00:00,000 --> 00:00:01,000\n你好\n",
    )
    DubbedVideo.objects.filter(pk=dub.pk).update(redub_after_job=True)
    with (
        mock.patch(
            "edxval.api.get_video_info",
            return_value={"client_video_id": "Intro", "duration": 9.0},
        ),
        mock.patch("edxval.api.is_video_available", return_value=False),
        mock.patch("edxval.api.create_video"),
        mock.patch.object(api, "save_transcript"),
    ):
        assert api.publish_dub_to_val(dub)  # ``dub`` still has the flag unset
    dub.refresh_from_db()
    assert dub.status == DubbedVideo.Status.READY
    assert dub.redub_after_job


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("published", "kept"), [("src-settle", False), ("dubbed", True), (None, False)]
)
def test_a_later_undo_settles_a_row_left_for_an_unpublished_draft(published, kept):
    usage, dub = _undo_setup("settle")
    DubbedVideoSwap.objects.filter(usage_key=usage).update(
        updated_at=timezone.now() - api.SWAP_IN_FLIGHT * 2
    )
    store = mock.MagicMock()
    store.get_item.return_value = _Block("src-settle", usage)  # draft restored
    published_id = dub.dubbed_edx_video_id if published == "dubbed" else published
    with (
        mock.patch("xmodule.modulestore.django.modulestore", return_value=store),
        mock.patch.object(api, "_published_video_id", return_value=published_id),
    ):
        counts = api.undo_course_swap(COURSE)
    assert counts == Counter(already_restored=1)
    assert DubbedVideoSwap.objects.filter(usage_key=usage).exists() is kept


@pytest.mark.django_db
@pytest.mark.parametrize(("spoken", "queued"), [(b"old", True), (b"new", False)])
def test_a_job_that_published_meanwhile_is_redubbed_at_once(spoken, queued):
    dub = DubbedVideo.objects.create(
        source_edx_video_id="src-race",
        language="zh-Hans",
        status=DubbedVideo.Status.READY,
        live_version=1,
        version=1,
        srt_sha256=api.transcript_sha256(spoken),
    )
    with mock.patch.object(api, "queue_dub", return_value=True) as queue:
        outcome = api._redub_after_running_job(dub.pk, b"new")  # noqa: SLF001
    assert queue.called is queued
    assert outcome == ("queued" if queued else None)
    dub.refresh_from_db()
    assert not dub.redub_after_job


def test_adding_a_language_keeps_the_built_in_voices():
    with override_settings(COURSE_DUBBING={"voices": {"es": "es-voice"}}):
        voices = dubbing_conf.dubbing_settings()["voices"]
    assert voices == {**dubbing_conf.DEFAULTS["voices"], "es": "es-voice"}


@pytest.mark.django_db
def test_undo_keeps_the_row_when_only_the_draft_moved_on():
    usage, dub = _undo_setup("moved-draft")
    store = mock.MagicMock()
    store.get_item.return_value = _Block("a-third-video", usage)
    with (
        mock.patch("xmodule.modulestore.django.modulestore", return_value=store),
        mock.patch.object(
            api, "_published_video_id", return_value=dub.dubbed_edx_video_id
        ),
    ):
        counts = api.undo_course_swap(COURSE)
    assert counts == Counter(changed_since_swap=1, published_still_dubbed=1)
    assert DubbedVideoSwap.objects.filter(usage_key=usage).exists()


@pytest.mark.django_db
def test_swap_skips_a_dub_whose_val_video_is_gone():

    dub = DubbedVideo.objects.create(
        source_edx_video_id="src-gone", language="zh-Hans", live_version=1
    )
    blocks = [_Block("src-gone", COURSE.make_usage_key("video", "gone"))]
    with (
        mock.patch("xmodule.modulestore.django.modulestore"),
        mock.patch.object(api, "_video_blocks", return_value=blocks),
        mock.patch.object(api, "course_language", return_value="zh-Hans"),
        mock.patch.object(api, "_enable_hls") as hls,
    ):
        counts = api.swap_course(COURSE)
    assert counts == Counter(dub_missing_in_val=1)
    assert not DubbedVideoSwap.objects.filter(dubbed_video=dub).exists()
    hls.assert_not_called()


@pytest.mark.django_db
def test_swap_reactivates_a_row_whose_block_is_back_on_the_dub():
    row = _swap_row()
    DubbedVideoSwap.objects.filter(pk=row.pk).update(active=False)
    blocks = [_Block(row.dubbed_video.dubbed_edx_video_id, row.usage_key)]
    with (
        mock.patch("xmodule.modulestore.django.modulestore"),
        mock.patch.object(api, "_video_blocks", return_value=blocks),
        mock.patch.object(api, "course_language", return_value="zh-Hans"),
    ):
        counts = api.swap_course(COURSE)
    assert counts == Counter(already_swapped=1)
    row.refresh_from_db()
    assert row.active


# --- review-pr round ----------------------------------------------------------


@pytest.mark.django_db
def test_a_transient_storage_error_while_publishing_repolls():
    from botocore.exceptions import EndpointConnectionError  # noqa: PLC0415

    dub = _transcoding_dub(version=2, live_version=1)
    error = EndpointConnectionError(endpoint_url="https://s3")
    _, delete_prefix, _, requeue = _poll(dub, ("COMPLETE", ""), publish=error)
    delete_prefix.assert_not_called()
    assert requeue.call_args.kwargs["args"] == [dub.pk, 2]
    assert dub.status == DubbedVideo.Status.TRANSCODING


@pytest.mark.django_db
def test_a_lasting_database_error_while_publishing_fails_the_dub():
    from django.db import IntegrityError  # noqa: PLC0415

    dub = _transcoding_dub(version=2, live_version=1)
    _, delete_prefix, _, requeue = _poll(
        dub, ("COMPLETE", ""), publish=IntegrityError("dup")
    )
    requeue.assert_not_called()
    assert dub.status == DubbedVideo.Status.FAILED
    delete_prefix.assert_called_once()


@pytest.mark.django_db
def test_a_job_out_of_listjobs_view_publishes_when_its_outputs_exist():
    dub = _transcoding_dub(version=2, live_version=1)
    _, _, publish, requeue = _poll(dub, ("UNKNOWN", ""), outputs=True)
    publish.assert_called_once()
    requeue.assert_not_called()


def test_ssl_errors_count_as_transient():
    from botocore.exceptions import SSLError  # noqa: PLC0415

    error = SSLError(endpoint_url="https://mc", error="handshake")
    assert dubbing_tasks._transient(error)  # noqa: SLF001


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("desktop", "expected"),
    [("https://cdn/x.mp4", "https://cdn/x.mp4"), ("s3://bucket/x.mp4", None)],
)
def test_resolve_source_accepts_only_https_desktop_mp4(desktop, expected):
    with (
        mock.patch(
            "edxval.api.get_urls_for_profiles", return_value={"desktop_mp4": desktop}
        ),
        mock.patch.object(dubbing_tasks.ovs, "find_original_url", return_value=None),
    ):
        if expected:
            assert dubbing_tasks._resolve_source("v")[0] == expected  # noqa: SLF001
        else:
            with pytest.raises(api.DubbingError):
                dubbing_tasks._resolve_source("v")  # noqa: SLF001


@pytest.mark.django_db
def test_swap_tracks_a_duplicated_swapped_block_so_undo_restores_it():
    row = _swap_row()
    dub = row.dubbed_video
    copy = _Block(dub.dubbed_edx_video_id, COURSE.make_usage_key("video", "copy"))
    original = _Block(dub.dubbed_edx_video_id, row.usage_key)
    with (
        mock.patch("xmodule.modulestore.django.modulestore"),
        mock.patch.object(api, "_video_blocks", return_value=[original, copy]),
        mock.patch.object(api, "course_language", return_value="zh-Hans"),
    ):
        assert api.swap_course(COURSE) == Counter(already_swapped=2)
    tracked = DubbedVideoSwap.objects.get(usage_key=copy.location)
    assert tracked.old_edx_video_id == dub.source_edx_video_id
    assert tracked.active


def test_subtitles_only_keeps_unsaved_translations_when_a_task_also_fails(tmp_path):
    from ol_openedx_course_translations.management.commands import (  # noqa: PLC0415
        translate_course,
    )

    command = translate_course.Command()
    command.stdout = mock.Mock()
    srt_text = b"1\n00:00:00,000 --> 00:00:01,000\nHi.\n"

    def fake_wait():
        (tmp_path / "video0-zh-Hans.srt").write_bytes(b"done")
        msg = "another task failed"
        raise RuntimeError(msg)

    with (
        mock.patch.object(
            translate_course, "course_source_video_ids", return_value=["a"]
        ),
        mock.patch.object(translate_course, "get_transcript", return_value=srt_text),
        mock.patch.object(
            translate_course.tempfile, "mkdtemp", return_value=str(tmp_path)
        ),
        mock.patch.object(command, "_add_file_translation_tasks"),
        mock.patch.object(command, "_wait_and_report_tasks", side_effect=fake_wait),
        mock.patch.object(
            translate_course, "save_transcript", side_effect=RuntimeError("val")
        ),
        pytest.raises(RuntimeError, match="another task failed"),
    ):
        command._translate_subtitles_only(COURSE, "en", "zh_HANS", tmp_path)  # noqa: SLF001
    assert (tmp_path / "video0-zh-Hans.srt").read_bytes() == b"done"


@pytest.mark.django_db
def test_a_permanent_listjobs_error_keeps_finished_outputs():
    dub = _transcoding_dub(version=2, live_version=1)
    _, delete_prefix, publish, _ = _poll(
        dub, _client_error("AccessDeniedException", 403), outputs=True
    )
    delete_prefix.assert_not_called()
    publish.assert_called_once()


def test_outputs_exist_needs_both_outputs():
    s3 = mock.Mock()
    s3.head_object.side_effect = [{}, _client_error("404", 404)]
    assert not aws.outputs_exist(s3, "bucket", "folder")
    s3.head_object.side_effect = None
    assert aws.outputs_exist(s3, "bucket", "folder")


@pytest.mark.django_db
def test_giving_up_without_any_readable_state_keeps_the_files():
    dub = _transcoding_dub(version=2, live_version=1)
    s3 = mock.Mock()
    s3.head_object.side_effect = _client_error("SlowDown", 503)
    with (
        override_settings(COURSE_DUBBING=POLL_SETTINGS),
        mock.patch.object(dubbing_tasks.aws, "s3_client", return_value=s3),
        mock.patch.object(dubbing_tasks.aws, "mediaconvert_client"),
        mock.patch.object(
            dubbing_tasks.aws,
            "job_status",
            side_effect=_client_error("AccessDenied", 403),
        ),
        mock.patch.object(dubbing_tasks.aws, "delete_prefix") as delete_prefix,
    ):
        dubbing_tasks.poll_dub_job.apply(args=[dub.pk, dubbing_tasks.MAX_POLLS])
    dub.refresh_from_db()
    assert dub.status == DubbedVideo.Status.FAILED
    delete_prefix.assert_not_called()


def test_outputs_exist_is_unsure_unless_s3_says_404():
    s3 = mock.Mock()
    s3.head_object.side_effect = _client_error("SlowDown", 503)
    assert aws.outputs_exist(s3, "bucket", "folder") is None


@pytest.mark.django_db
def test_an_unreadable_poll_before_the_deadline_keeps_polling():
    dub = _transcoding_dub(version=2, live_version=1)
    s3 = mock.Mock()
    s3.head_object.side_effect = _client_error("SlowDown", 503)
    with (
        override_settings(COURSE_DUBBING=POLL_SETTINGS),
        mock.patch.object(dubbing_tasks.aws, "s3_client", return_value=s3),
        mock.patch.object(dubbing_tasks.aws, "mediaconvert_client"),
        mock.patch.object(
            dubbing_tasks.aws,
            "job_status",
            side_effect=_client_error("ThrottlingException", 400),
        ),
        mock.patch.object(dubbing_tasks.aws, "delete_prefix") as delete_prefix,
        mock.patch.object(dubbing_tasks.poll_dub_job, "apply_async") as requeue,
    ):
        dubbing_tasks.poll_dub_job.apply(args=[dub.pk, 1])
    dub.refresh_from_db()
    assert requeue.call_args.kwargs["args"] == [dub.pk, 2]
    assert dub.status == DubbedVideo.Status.TRANSCODING
    delete_prefix.assert_not_called()


def test_outputs_exist_is_unsure_on_network_errors():
    from botocore.exceptions import EndpointConnectionError  # noqa: PLC0415

    s3 = mock.Mock()
    s3.head_object.side_effect = EndpointConnectionError(endpoint_url="https://s3")
    assert aws.outputs_exist(s3, "bucket", "folder") is None


def test_fit_plan_starts_the_closing_sentence_early_before_a_trailing_tag():
    conf = {"min_speed": 0.8, "max_speed": 1.3}
    groups = [*_closing_groups(118), [timing.Cue(119.95, 120.0, "[音乐]", silent=True)]]
    plan = dubbing_tasks._fit_plan(groups, [7.0, 1.2, 0.0], 120.0, conf)  # noqa: SLF001
    assert plan.placements[1][0] < 119.9  # noqa: PLR2004


def test_tts_reports_a_lasting_network_error_as_tts_error():
    session = mock.Mock()
    session.post.side_effect = requests.ConnectionError("down")
    with (
        mock.patch.object(tts.time, "sleep"),
        pytest.raises(tts.TTSError, match="after"),
    ):
        tts.speak("你好", api_key="k", model="m", voice="v", session=session)
    assert session.post.call_count == tts.TTS_ATTEMPTS


def test_dub_task_is_redelivered_if_its_worker_dies():
    # _claim's heartbeat takeover only runs if the broker redelivers the task.
    assert dubbing_tasks.dub_video_task.acks_late
    assert dubbing_tasks.dub_video_task.reject_on_worker_lost


@pytest.mark.django_db
def test_polls_go_to_the_poll_queue_not_behind_the_dubs():
    dub = _transcoding_dub(version=2, live_version=1)
    _, _, _, requeue = _poll(dub, ("PROGRESSING", ""))
    assert requeue.call_args.kwargs["queue"] == "edx.cms.core.default"


def test_find_original_url_finds_an_uppercase_extension():
    hexkey = "ab" * 16
    session = mock.Mock()
    session.head.side_effect = lambda url, **_: _head(
        200 if url.endswith("/video.MOV") else 403
    )
    urls = [f"https://cdn.example/transcoded/{hexkey}/video_custom.mp4"]
    assert ovs.find_original_url(urls, session).endswith("/video.MOV")


@pytest.mark.django_db
def test_resume_polling_uses_the_poll_queue(django_capture_on_commit_callbacks):
    dub = _transcoding_dub(version=1)
    with (
        mock.patch.object(dubbing_tasks.poll_dub_job, "apply_async") as poll,
        django_capture_on_commit_callbacks(execute=True),
    ):
        api.resume_polling(dub)
    assert poll.call_args.kwargs["queue"] == "edx.cms.core.default"


@override_settings(COURSE_DUBBING={})
def test_admin_redub_refuses_without_settings():
    from ol_openedx_course_translations import admin as plugin_admin  # noqa: PLC0415

    modeladmin = mock.Mock()
    with mock.patch.object(plugin_admin, "requeue_stuck_or_failed") as requeue:
        plugin_admin.DubbedVideoAdmin.redub(modeladmin, mock.Mock(), [mock.Mock()])
    requeue.assert_not_called()
    assert "storage_bucket" in modeladmin.message_user.call_args.args[1]


def test_admin_actions_use_the_poll_queue():
    from ol_openedx_course_translations import admin as plugin_admin  # noqa: PLC0415

    log = mock.Mock(target_course_key=COURSE)
    task = mock.Mock()
    plugin_admin._queue_for_target_runs(  # noqa: SLF001
        mock.Mock(), mock.Mock(), [log], task, "Swap"
    )
    assert task.apply_async.call_args.kwargs["queue"] == "edx.cms.core.default"
