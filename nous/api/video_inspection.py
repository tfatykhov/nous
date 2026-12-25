"""Bounded decoding of private, seekable videos for chat and Telegram."""

import hashlib
import io
import json
import math
import subprocess
import tempfile
import time
from typing import BinaryIO

from PIL import Image, ImageStat

from nous.utils import command_start


class VideoRefused(ValueError):
    pass


def _reader(snapshot: BinaryIO, *, webm: bool, timeout: float):
    snapshot.flush()
    fd = snapshot.fileno()
    demuxer = "matroska,webm" if webm else "mov"
    source = [
        "-protocol_whitelist",
        "fd",
        "-format_whitelist",
        demuxer,
        "-f",
        "matroska" if webm else "mov",
        *([] if webm else ["-enable_drefs", "0", "-use_absolute_path", "0"]),
        "-i",
        "fd:",
    ]
    deadline = time.monotonic() + timeout

    def run(tool: str, args: list[str], limit: int = 65536) -> bytes:
        # There is no shell, inherited credential environment, playlist demuxer or network protocol.
        # The result is a regular temp file so RLIMIT_FSIZE bounds output even on malformed input.
        command = [
            "/usr/bin/prlimit",
            "--as=1610612736",
            "--cpu=8",
            f"--fsize={limit}",
            "--",
            f"/usr/bin/{tool}",
            "-v",
            "error",
            "-max_alloc",
            "67108864",
            *args,
        ]
        try:
            # Its standard input is the file, opened for reading only and with a position of its own: the user it
            # runs as needs no right to the file.
            with open(f"/proc/self/fd/{fd}", "rb") as private, tempfile.TemporaryFile() as output:
                subprocess.run(
                    command,
                    check=True,
                    stdin=private,
                    stdout=output,
                    stderr=subprocess.DEVNULL,
                    **command_start({"LANG": "C", "OPENBLAS_NUM_THREADS": "1"}),
                    timeout=max(0.01, deadline - time.monotonic()),
                )
                output.seek(0)
                return output.read(limit)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:  # KeyError: no such user
            raise VideoRefused("The video could not be verified within the media inspection limits.") from exc

    decoder = ["-nostdin", "-xerror", "-threads", "1", "-filter_threads", "1"]
    return run, source, decoder


def video_preview(snapshot: BinaryIO, *, webm: bool) -> tuple[bytes, int, int, int]:
    """JPEG, display width and height, and whole seconds. Both attempts share a deadline."""
    run, source, decoder = _reader(snapshot, webm=webm, timeout=3)
    probe = json.loads(
        run(
            "ffprobe",
            [
                *source,
                "-select_streams",
                "V:0",
                "-show_entries",
                "format=duration:stream=width,height:stream_side_data=rotation",
                "-of",
                "json",
            ],
        )
    )
    if not probe.get("streams"):
        raise VideoRefused("No picture track.")
    track = probe["streams"][0]
    width, height = track["width"], track["height"]
    duration = float(probe["format"].get("duration", 0))
    if not math.isfinite(duration) or duration <= 0 or min(width, height) <= 0:
        raise VideoRefused("No usable duration or size.")
    # ffmpeg autorotates the frame before scaling. Reserve the same shape for the original.
    if any(side.get("rotation", 0) % 180 == 90 for side in track.get("side_data_list", [])):
        width, height = height, width

    def frame(seconds: float) -> bytes:
        return run(
            "ffmpeg",
            [
                *decoder,
                "-ss",
                str(seconds),
                *source,
                "-map",
                "0:V:0",
                "-frames:v",
                "1",
                "-vf",
                "scale=w='min(iw,1280)':h='min(ih,1280)':force_original_aspect_ratio=decrease",
                "-threads",
                "1",
                "-pix_fmt",
                "yuvj420p",
                "-q:v",
                "3",
                "-f",
                "mjpeg",
                "pipe:1",
            ],
            limit=4 * 1024**2,
        )

    # Seeking beyond the last timestamp of a single-frame clip yields no picture.
    jpeg = frame(0 if duration < 1 else min(1, duration / 10))
    with Image.open(io.BytesIO(jpeg), formats=["JPEG"]) as picture:
        light = ImageStat.Stat(picture.convert("L")).mean[0]
    if light < 12 or light > 243:
        try:
            later = frame(duration / 2)
            if later:
                jpeg = later
        except VideoRefused:
            pass  # The first frame is still usable.
    return jpeg, width, height, max(1, round(duration))


def inspect_video(snapshot: BinaryIO, *, require_audio: bool) -> dict:
    snapshot.seek(0)
    if snapshot.read(8)[4:] != b"ftyp":
        raise VideoRefused("A native video delivery requires an MP4 file.")
    run, source, decoder = _reader(snapshot, webm=False, timeout=30)
    raw_duration = run("ffprobe", [*source, "-show_entries", "format=duration", "-of", "csv=p=0"])
    try:
        duration = float(raw_duration)
    except ValueError as exc:
        raise VideoRefused("The MP4 has no readable duration.") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise VideoRefused("The MP4 has no positive finite duration.")

    samples = []
    for seconds in sorted({0.0, round(max(0, duration / 2 - 0.5), 3), round(max(0, duration * 0.9 - 0.5), 3)}):
        frame = run(
            "ffmpeg",
            [
                *decoder,
                "-ss",
                str(seconds),
                *source,
                "-map",
                "0:V:0",
                "-frames:v",
                "1",
                "-vf",
                "scale=32:32",
                "-pix_fmt",
                "gray",
                "-threads",
                "1",
                "-f",
                "rawvideo",
                "pipe:1",
            ],
        )
        if len(frame) != 1024:
            raise VideoRefused("A sampled MP4 video frame could not be decoded.")
        samples.append({"seconds": seconds, "sha256": hashlib.sha256(frame).hexdigest()})

    if require_audio:
        audio = run(
            "ffmpeg",
            [*decoder, *source, "-map", "0:a:0", "-t", "0.25", "-ac", "1", "-ar", "8000", "-f", "s16le", "pipe:1"],
        )
        if len(audio) < 2:
            raise VideoRefused("The required audio track has no decodable samples.")
    return {"duration_seconds": duration, "samples": samples, "audio_checked": require_audio}
