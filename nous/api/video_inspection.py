"""Inspect a private, seekable MP4 snapshot before an owner-authorized Telegram video send."""

import hashlib
import math
import subprocess
import tempfile
import time
from typing import BinaryIO


class VideoRefused(ValueError):
    pass


def inspect_video(snapshot: BinaryIO, *, require_audio: bool) -> dict:
    snapshot.seek(0)
    if snapshot.read(8)[4:] != b"ftyp":
        raise VideoRefused("A native video delivery requires an MP4 file.")
    snapshot.flush()
    fd = snapshot.fileno()
    source = [
        "-protocol_whitelist",
        "file",
        "-format_whitelist",
        "mov",
        "-f",
        "mov",
        "-enable_drefs",
        "0",
        "-use_absolute_path",
        "0",
        "-i",
        f"/proc/self/fd/{fd}",
    ]
    deadline = time.monotonic() + 30

    def run(tool: str, args: list[str]) -> bytes:
        # There is no shell, inherited credential environment, playlist demuxer or network protocol.
        # The result is a regular temp file so RLIMIT_FSIZE bounds output even on malformed input.
        command = [
            "/usr/bin/prlimit",
            "--as=1610612736",
            "--cpu=8",
            "--fsize=65536",
            "--",
            f"/usr/bin/{tool}",
            "-v",
            "error",
            "-max_alloc",
            "67108864",
            *args,
        ]
        try:
            with tempfile.TemporaryFile() as output:
                subprocess.run(
                    command,
                    check=True,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.DEVNULL,
                    env={"LANG": "C", "OPENBLAS_NUM_THREADS": "1"},
                    pass_fds=(fd,),
                    timeout=max(0.01, deadline - time.monotonic()),
                )
                output.seek(0)
                return output.read(65536)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise VideoRefused("The MP4 could not be verified within the media inspection limits.") from exc

    raw_duration = run("ffprobe", [*source, "-show_entries", "format=duration", "-of", "csv=p=0"])
    try:
        duration = float(raw_duration)
    except ValueError as exc:
        raise VideoRefused("The MP4 has no readable duration.") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise VideoRefused("The MP4 has no positive finite duration.")

    decoder = ["-nostdin", "-xerror", "-threads", "1", "-filter_threads", "1"]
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
