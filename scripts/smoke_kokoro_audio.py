"""No-upload smoke check: real Kokoro-82M audio with the configured voice.

Synthesizes a short phrase with TTS_VOICE=am_fenrir (the voice configured
for all three CurioStick slots), writes a 24 kHz mono PCM WAV, and asserts
the audio is non-silent. No YouTube, no LLM, no upload, no Edge TTS.
"""
from __future__ import annotations

import array
import math
import sys
import wave
from pathlib import Path

from purffle_shorts.config import Settings
from purffle_shorts.tts import _kokoro

TEXT = "CurioStick Kokoro smoke test: verifying real, non-silent audio."
OUT_DIR = Path("output_videos") / "smoke-kokoro"


def main() -> int:
    settings = Settings(tts_engine="kokoro", tts_voice="am_fenrir", language="en", upload=False)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path, _words, voice = _kokoro(TEXT, OUT_DIR, settings)

    with wave.open(str(path), "rb") as w:
        rate = w.getframerate()
        channels = w.getnchannels()
        frames = w.readframes(w.getnframes())
    if rate != 24000 or channels != 1:
        print(f"FAIL: expected 24000 Hz mono, got {rate} Hz {channels} ch", file=sys.stderr)
        return 1
    samples = array.array("h")
    samples.frombytes(frames)
    if not samples:
        print("FAIL: no PCM samples", file=sys.stderr)
        return 1
    rms = math.sqrt(sum(s * s for s in samples) / len(samples))
    if rms <= 50:
        print(f"FAIL: audio is silent (RMS={rms:.1f})", file=sys.stderr)
        return 1
    print(f"OK: Kokoro audio voice={voice} path={path} rms={rms:.1f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
