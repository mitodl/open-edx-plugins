"""
Fit spoken sentences to the original video's timing.

Pure functions, ported from the hq#14431 R&D pipeline (``percue --whole``):
cues are grouped into sentences, each sentence is spoken in one TTS call and
stretched to fit the span its English cues covered, and the subtitles are
retimed to where the speech actually plays.
"""

import json
import re
from dataclasses import dataclass, field
from datetime import timedelta
from itertools import pairwise

import srt

from ol_openedx_course_translations.utils.constants import SENTENCE_END

# Speaker labels are shown in subtitles but must not be read aloud.
SPEAKER_LABEL = re.compile(r"^(讲师|教授|[A-Z][A-Z0-9 .]+)[：:]\s*")  # noqa: RUF001
# An all-caps label needs this many letters to count as a speaker, so acronyms
# such as "AI:" or "GPU:" are still spoken.
MIN_LABEL_LETTERS = 5
# Sound tags such as "[MUSIC]", "[音乐]" or "【笑声】" are shown, never spoken.
# Only all-caps words or CJK inside [], so maths like "[0, 1]" or "a[i]" stays.
SOUND_TAG = re.compile(r"\[(?:[A-Z][A-Z ]+|[\u4e00-\u9fff]+)\]|【[^】]*】")
# A cue with nothing spoken still shows for at least this long.
MIN_SILENT_CUE_S = 1.0
CJK = "\u3000-\u9fff\uff00-\uffef"
CJK_GAP = re.compile(rf"(?<=[{CJK}]) (?=[{CJK}])")
LATE_TOLERANCE_S = 0.05
LONG_GAP_S = 1.5
# Captions without sentence punctuation would otherwise become one TTS call
# for the whole video.
MAX_GROUP_CUES = 8
MAX_GROUP_CHARS = 400
MS_PER_S = 1000


@dataclass
class Cue:
    """One subtitle cue, in seconds."""

    start: float
    end: float
    text: str
    # Nothing is spoken for it (a label or sound tag): it may overlap speech.
    silent: bool = False


@dataclass
class DubPlan:
    """Where each sentence clip plays, plus the retimed subtitles."""

    placements: list[tuple[float, float]]  # (start_s, speed) per sentence
    cues: list[Cue]
    metrics: dict = field(default_factory=dict)


def cues_from_transcript(content: bytes | str) -> list[Cue]:
    """Parse a VAL transcript, stored either as SRT or as SJSON."""
    text = content.decode("utf-8-sig") if isinstance(content, bytes) else content
    stripped = text.lstrip()
    if stripped.startswith("{"):
        data = json.loads(stripped)
        return [
            Cue(start / MS_PER_S, end / MS_PER_S, line.strip())
            for start, end, line in zip(data["start"], data["end"], data["text"])
            if line.strip()
        ]
    return [
        Cue(
            item.start.total_seconds(),
            item.end.total_seconds(),
            " ".join(item.content.split()),
        )
        for item in srt.parse(text)
        if item.content.strip()
    ]


def clamp_cues(cues: list[Cue], end_s: float) -> list[Cue]:
    """
    Keep cues within the video: subtitles often run a little past its end.

    Otherwise the last sentence's slot ends after the video and its speech
    would be planned past the end (plan_dub may start it early instead).
    """
    return [
        # max(): a malformed cue ending before it starts becomes zero-length.
        Cue(cue.start, max(min(cue.end, end_s), cue.start), cue.text)
        for cue in cues
        if cue.start < end_s  # a cue entirely after the video is not spoken
    ]


def join_text(texts: list[str]) -> str:
    """Join cue texts into one line; CJK text is written without spaces."""
    return CJK_GAP.sub("", " ".join(t.strip() for t in texts if t.strip()))


def spoken_text(texts: list[str]) -> str:
    """Return a sentence as it is read aloud: joined, speaker labels dropped."""
    # Tags first, so a label after a leading tag is still dropped.
    return join_text(
        [_drop_label(" ".join(SOUND_TAG.sub("", t).split())) for t in texts]
    )


def _drop_label(text: str) -> str:
    match = SPEAKER_LABEL.match(text)
    if not match:
        return text
    label = match.group(1)
    letters = sum(ch.isalpha() for ch in label)
    if label.isascii() and letters < MIN_LABEL_LETTERS:
        return text
    return text[match.end() :]


def group_sentences(cues: list[Cue]) -> list[list[Cue]]:
    """
    Group consecutive cues into sentences.

    A group ends at a cue that ends a sentence, before a pause longer than
    LONG_GAP_S (so speech is not moved across it; only the last spoken
    sentence may start early, see plan_dub), or at MAX_GROUP_CUES cues
    or MAX_GROUP_CHARS characters. A cue with nothing to say (a sound tag or
    speaker label) is a group of its own, so the speech after "[MUSIC]" is
    not pulled back to the tag's start.
    """
    groups: list[list[Cue]] = []
    buffer: list[Cue] = []
    for cue in cues:
        if buffer and cue.start - buffer[-1].end > LONG_GAP_S:
            groups.append(buffer)
            buffer = []
        if not spoken_text([cue.text]):
            if buffer:
                groups.append(buffer)
                buffer = []
            groups.append([cue])
            continue
        buffer.append(cue)
        too_long = len(buffer) >= MAX_GROUP_CUES or (
            sum(len(c.text) for c in buffer) >= MAX_GROUP_CHARS
        )
        if SENTENCE_END.search(cue.text) or too_long:
            groups.append(buffer)
            buffer = []
    if buffer:
        groups.append(buffer)
    return groups


def char_cuts(chunks: list[str], total: float) -> list[float]:
    """Each chunk after the first starts in proportion to the characters before it."""
    sizes = [max(len(c), 1) for c in chunks]
    return [total * sum(sizes[:i]) / sum(sizes) for i in range(1, len(sizes))]


def plan_dub(
    groups: list[list[Cue]],
    durations: list[float],
    *,
    min_speed: float,
    max_speed: float,
) -> DubPlan:
    """
    Place one clip per sentence and retime its cues.

    Each clip is stretched between ``min_speed`` and ``max_speed`` to fill the
    span its cues covered, starts at the sentence start or right after the
    previous clip (never overlapping), and its cues are split by character
    count within the clip. The last spoken sentence may start early, into the
    silence after the previous clip, when its slot is too short: nothing
    follows that it could catch up in.
    """
    placements: list[tuple[float, float]] = []
    cues: list[Cue] = []
    speeds: list[float] = []
    gaps = 0
    cursor = 0.0
    last_spoken = next(
        (g for g, d in zip(reversed(groups), reversed(durations)) if d > 0), None
    )
    for group, total in zip(groups, durations, strict=True):
        if total <= 0:
            # Nothing spoken (e.g. a speaker label alone): keep the cues on
            # screen at their own times, without moving the speech cursor.
            for c in group:
                begin = max(c.start, cursor)
                end = max(c.end, begin + MIN_SILENT_CUE_S)
                cues.append(Cue(begin, end, c.text, silent=True))
            placements.append((max(group[0].start, cursor), 1.0))
            continue
        start = max(group[0].start, cursor)
        if group is last_spoken:
            start = max(cursor, min(start, group[-1].end - total / max_speed))
        # The time left in the sentence's slot from where it actually starts,
        # so a sentence pushed late by earlier speech speeds up to catch up.
        slot = group[-1].end - start
        speed = max_speed if slot <= 0 else total / slot
        speed = min(max(speed, min_speed), max_speed)
        if cues and start - cursor > LONG_GAP_S:
            gaps += 1
        cuts = char_cuts([c.text for c in group], total)
        bounds = [0.0] + [t / speed for t in cuts] + [total / speed]
        for cue, begin, finish in zip(group, bounds, bounds[1:]):
            cues.append(Cue(start + begin, start + finish, cue.text))
        placements.append((start, speed))
        speeds.append(speed)
        cursor = start + total / speed
    for current, following in pairwise(cues):
        if not current.silent:
            current.end = min(current.end, following.start)
    late = [
        placed.start - original.start
        # strict: every branch above emits exactly one cue per input cue.
        for placed, original in zip(cues, (c for g in groups for c in g), strict=True)
        if placed.start - original.start > LATE_TOLERANCE_S
    ]
    metrics = {
        "sentences": len(groups),
        "cues": len(cues),
        "min_speed": round(min(speeds), 3) if speeds else None,
        "max_speed": round(max(speeds), 3) if speeds else None,
        "sped_up": sum(s > 1 for s in speeds),
        "slowed": sum(s < 1 for s in speeds),
        "cues_late": len(late),
        "max_late_s": round(max(late, default=0.0), 2),
        "long_gaps": gaps,
        "speech_end_s": round(cursor, 2),
    }
    return DubPlan(placements=placements, cues=cues, metrics=metrics)


def render_srt(cues: list[Cue]) -> str:
    """Render cues as an SRT document."""
    return srt.compose(
        srt.Subtitle(
            index=i,
            start=timedelta(seconds=c.start),
            end=timedelta(seconds=c.end),
            content=c.text,
        )
        for i, c in enumerate(cues, 1)
    )
