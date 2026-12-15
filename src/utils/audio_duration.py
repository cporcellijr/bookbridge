"""Audiobook lengths: an audio file's via ``ffprobe``, and a mapping's whole-book total.

A plain subprocess call rather than ``Transcriber.get_audio_duration``, whose module
pulls in the transcription stack's heavier dependencies.
"""

import logging
import math
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional, Union

logger = logging.getLogger(__name__)

# ffprobe reads only the container header, so a local file answers in well under a
# second. A stuck process would otherwise block whatever is waiting on the length.
FFPROBE_TIMEOUT_SECONDS = 60


def probe_duration_seconds(path: Union[str, Path]) -> Optional[float]:
    """The duration, in seconds, of an audio file via ``ffprobe``.

    Returns ``None`` -- never raises -- on any failure, so a caller can carry on
    without the length instead of failing the whole job.
    """
    cmd = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
    ]
    try:
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True,
                                timeout=FFPROBE_TIMEOUT_SECONDS)
        return float(result.stdout.strip())
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError, ValueError) as e:
        logger.warning("Could not probe audio duration for '%s': %s", path, e, exc_info=True)
        return None


def _positive_seconds(value: Any) -> Optional[float]:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def mapping_audio_duration(supplied: Any, audio_source: Optional[str], audio_source_id: Any,
                           get_bookorbit_client: Callable[[], Any]) -> Optional[float]:
    """The whole-book length, in seconds, a mapping writer stores, or None to keep the stored one.

    A positive ``supplied`` value wins. Otherwise a BookOrbit audiobook's total comes
    from its book detail (never a per-track length). None means nothing usable, so the
    caller keeps the mapping's existing duration instead of overwriting it with zero.
    """
    seconds = _positive_seconds(supplied)
    if seconds is not None or str(audio_source or "").lower() != "bookorbit" or not audio_source_id:
        return seconds
    try:
        client = get_bookorbit_client()
        if client is None or not client.is_configured():
            return None
        return _positive_seconds((client.get_audiobook_info(str(audio_source_id)) or {}).get("duration_seconds"))
    except Exception as e:
        logger.warning("Could not read the BookOrbit duration for audiobook %s: %s", audio_source_id, e, exc_info=True)
        return None
