"""Estimate a track's tempo from local audio using librosa's beat tracker."""

from __future__ import annotations

import subprocess
from pathlib import Path

import librosa
import numpy as np

SAMPLE_RATE = 22050
HOP_LENGTH = 220


def estimate_bpm(path: Path) -> int | None:
    decoded = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
         "-f", "mov", "-i", str(path),
         "-map", "0:a:0", "-ac", "1", "-ar", str(SAMPLE_RATE), "-t", "90",
         "-f", "f32le", "pipe:1"],
        capture_output=True, check=True, timeout=120,
    )
    samples = np.frombuffer(decoded.stdout, dtype="<f4")
    if samples.size < SAMPLE_RATE * 12 or np.max(np.abs(samples)) < 0.001:
        return None

    onsets = librosa.onset.onset_strength(y=samples, sr=SAMPLE_RATE, hop_length=HOP_LENGTH)
    if np.max(onsets) <= 0:
        return None
    _, beats = librosa.beat.beat_track(onset_envelope=onsets, sr=SAMPLE_RATE,
                                       hop_length=HOP_LENGTH)
    if len(beats) < 10:
        return None

    intervals = np.diff(beats)
    period = float(np.median(intervals))
    bpm = 60 * SAMPLE_RATE / (HOP_LENGTH * period)
    if not 40 <= bpm <= 240 or np.mean(np.abs(intervals - period) < 0.1 * period) < 0.8:
        return None
    return round(bpm)
