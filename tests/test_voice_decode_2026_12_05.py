"""Voice input decode path (2026-12-05).

/api/voice/transcribe returned 500 because faster-whisper 1.2.x calls
``av.open(..., metadata_errors="ignore")`` and PyAV 19 removed that keyword.
requirements.txt now caps ``av`` below 19; these tests catch a venv or image
that drifted outside the supported range.
"""

import math
import re
import struct
import wave
from pathlib import Path

import pytest

REQUIREMENTS = Path(__file__).resolve().parent.parent / "requirements.txt"
AV_MIN = (11,)
AV_MAX_EXCLUSIVE = (19,)


def _version_tuple(text):
    return tuple(int(p) for p in re.findall(r"\d+", text)[:3])


def _write_wav(path, seconds=1, rate=16000):
    frames = b"".join(
        struct.pack("<h", int(8000 * math.sin(2 * math.pi * 440 * i / rate)))
        for i in range(seconds * rate)
    )
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames)


def test_requirements_cap_av_below_19():
    lines = [ln.split("#", 1)[0].strip() for ln in REQUIREMENTS.read_text().splitlines()]
    av_lines = [ln for ln in lines if re.match(r"^av\s*[<>=!~]", ln)]
    assert av_lines, "requirements.txt must pin av (faster-whisper needs av < 19)"
    upper = re.search(r"<\s*([\d.]+)", av_lines[0])
    assert upper, f"av pin has no upper bound: {av_lines[0]}"
    assert _version_tuple(upper.group(1)) <= AV_MAX_EXCLUSIVE


def test_installed_av_in_supported_range():
    pytest.importorskip("faster_whisper")
    import av

    ver = _version_tuple(av.__version__)
    assert AV_MIN <= ver < AV_MAX_EXCLUSIVE, (
        f"av {av.__version__} is outside >=11,<19; faster-whisper decode will fail"
    )


def test_decode_audio_on_tiny_wav(tmp_path):
    pytest.importorskip("faster_whisper")
    from faster_whisper.audio import decode_audio

    wav = tmp_path / "tone.wav"
    _write_wav(wav)
    samples = decode_audio(str(wav), sampling_rate=16000)
    assert len(samples) == 16000
