# /// script
# requires-python = ">=3.13,<3.14"
# dependencies = ["faster-whisper==1.2.1", "ctranslate2==4.9.0"]
# ///
"""Run with uv run --script _watch_transcribe.py AUDIO_FILE MODEL_DIRECTORY FFMPEG."""

import subprocess
import sys
from pathlib import Path

import numpy as np
from faster_whisper import BatchedInferencePipeline, WhisperModel


def transcribe(audio: Path, model: Path, ffmpeg_path: str) -> None:
    ffmpeg = subprocess.run(
        [ffmpeg_path, "-v", "error", "-i", str(audio), "-t", "900", "-f", "f32le", "-ac", "1", "-ar", "16000", "-"],
        capture_output=True, check=True, timeout=45,
    )
    waveform = np.frombuffer(ffmpeg.stdout, dtype=np.float32)
    engine = BatchedInferencePipeline(WhisperModel(
        str(model), device="mps", compute_type="float16", local_files_only=True,
    ))
    segments, _ = engine.transcribe(waveform, language="zh", beam_size=1, batch_size=6, without_timestamps=False)
    for segment in segments:
        second = int(segment.start)
        print(f"{second // 60:02d}:{second % 60:02d} {segment.text.strip()}")


if __name__ == "__main__":
    transcribe(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
