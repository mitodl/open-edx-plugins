"""Audio steps that need ffmpeg: decode TTS clips, stretch them, build the track."""

import subprocess
from collections.abc import Iterable
from pathlib import Path

SAMPLE_RATE = 24000  # Hz, 16-bit mono while the track is assembled
BYTES_PER_SAMPLE = 2
# MediaConvert's AAC outputs are 44.1 kHz (stereo HLS, mono mp4); hand it
# 44.1 kHz stereo so it never has to upmix.
OUTPUT_SAMPLE_RATE = 44100
OUTPUT_CHANNELS = 2
RAW_ARGS = ["-f", "s16le", "-ac", "1", "-ar", str(SAMPLE_RATE)]


class AudioError(Exception):
    """ffmpeg failed; the message carries the end of its stderr."""


def _ffmpeg(args: list, data: bytes | bytearray | None = None) -> bytes:
    try:
        # Arguments are built here from numbers and paths, never from user input.
        return subprocess.run(  # noqa: S603
            ["ffmpeg", "-v", "error", "-y", *args],  # noqa: S607
            input=data,
            capture_output=True,
            check=True,
        ).stdout
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or b"").decode("utf-8", "replace")[-500:]
        msg = f"ffmpeg exited {error.returncode}: {detail.strip()}"
        raise AudioError(msg) from error


def decode(audio: bytes) -> bytes:
    """Decode any audio ffmpeg reads (mp3 from TTS) to raw 24 kHz s16 mono."""
    return _ffmpeg(["-i", "pipe:0", *RAW_ARGS, "pipe:1"], audio)


def seconds(pcm: bytes) -> float:
    """Length of raw 24 kHz s16 mono audio in seconds."""
    return len(pcm) / BYTES_PER_SAMPLE / SAMPLE_RATE


def stretch(pcm: bytes, speed: float) -> bytes:
    """Play raw audio ``speed`` times faster (below 1 is slower), pitch kept."""
    if abs(speed - 1) < 1e-3:  # noqa: PLR2004
        return pcm
    return _ffmpeg(
        [
            *RAW_ARGS,
            "-i",
            "pipe:0",
            "-filter:a",
            f"atempo={speed:.4f}",
            *RAW_ARGS,
            "pipe:1",
        ],
        pcm,
    )


def build_track(
    pieces: Iterable[tuple[float, bytes]], duration_s: float, path: Path
) -> float:
    """
    Paste ``(start_s, pcm)`` pieces into silence ``duration_s`` long.

    Writes a stereo 44.1 kHz WAV to ``path`` and returns how many seconds of
    speech fell past the end of the video and were cut.
    """
    track = bytearray(int(duration_s * SAMPLE_RATE) * BYTES_PER_SAMPLE)
    overrun = 0.0
    for start, pcm in pieces:
        offset = int(start * SAMPLE_RATE) * BYTES_PER_SAMPLE
        room = max(0, len(track) - offset)
        if len(pcm) > room:
            overrun = max(overrun, seconds(pcm[room:]))
        track[offset : offset + min(len(pcm), room)] = pcm[:room]
    _ffmpeg(
        [
            *RAW_ARGS,
            "-i",
            "pipe:0",
            "-ac",
            str(OUTPUT_CHANNELS),
            "-ar",
            str(OUTPUT_SAMPLE_RATE),
            "-c:a",
            "pcm_s16le",
            str(path),
        ],
        track,  # not bytes(track): a second full copy of an hour is ~170 MB
    )
    return overrun
