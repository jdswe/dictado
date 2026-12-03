"""Dictation: records the microphone and transcribes it while you speak.

Whisper on the CPU takes a while, so waiting until the end made long
dictations slow: two minutes of speech took almost two minutes more. Now every
finished stretch of speech (cut at a pause, so no word is split) is
transcribed in the background while you keep talking; on stop only the last
few seconds are left.
"""

from __future__ import annotations

import datetime as dt
import logging
import threading
import time
from pathlib import Path
from typing import Callable

import numpy as np

from dictado.audio import RATE, Capture, rms
from dictado.engine import Engine, Result

log = logging.getLogger(__name__)

CHUNK_MIN = 6.0      # seconds of speech before a stretch is transcribed early
CHUNK_MAX = 28.0     # Whisper sees 30 s at a time: cut before that even without a long pause
PAUSE_MIN = 0.5      # a pause at least this long is a safe place to cut
TAIL_GUARD = 0.4     # the pause must end this long before the newest audio
POLL = 0.5


class Recorder:
    def __init__(self, target: str = "", on_level: Callable[[float], None] | None = None):
        self.on_level = on_level
        self._blocks: list[np.ndarray] = []
        self._lock = threading.Lock()
        self._capture = Capture("mic", self._feed, target=target, name="Dictado")

    def _feed(self, block: np.ndarray, _t: float) -> None:
        with self._lock:
            self._blocks.append(block)
        if self.on_level:
            # Approximate 0..1 level (log scale, -60 dB .. 0 dB).
            level = rms(block)
            db = 20 * np.log10(max(level, 1e-6))
            self.on_level(float(np.clip((db + 60) / 60, 0, 1)))

    def start(self) -> None:
        self._capture.start()

    @property
    def samples(self) -> int:
        with self._lock:
            return sum(b.size for b in self._blocks)

    def audio(self, start: int = 0, end: int | None = None) -> np.ndarray:
        with self._lock:
            audio = np.concatenate(self._blocks) if self._blocks else np.zeros(0, np.float32)
        return audio[start:end]

    def stop(self) -> np.ndarray:
        self._capture.stop()
        with self._lock:
            audio = np.concatenate(self._blocks) if self._blocks else np.zeros(0, np.float32)
            self._blocks = []
        return audio

    @property
    def alive(self) -> bool:
        return self._capture.alive


def save_dictation(folder: Path, text: str, when: dt.datetime | None = None) -> Path:
    when = when or dt.datetime.now()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{when:%Y-%m-%d}.txt"
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"[{when:%H:%M:%S}] {text}\n")
    return path


def find_cut(stamps: list[dict], length: int, *, chunk_min: float = CHUNK_MIN, chunk_max: float = CHUNK_MAX,
             pause_min: float = PAUSE_MIN, tail_guard: float = TAIL_GUARD) -> int | None:
    """Where to cut `length` samples of pending audio, given its VAD stamps.

    The cut goes in the middle of the last pause of at least `pause_min` that
    is past `chunk_min` and fully heard (it ends `tail_guard` before the newest
    audio). With `chunk_max` of audio and no such pause, the longest pause, or
    the end of the last finished speech, is used so a chunk never passes 30 s.
    Returns None while it is better to wait.
    """
    if length < chunk_min * RATE:
        return None
    if not stamps:
        # Only silence so far: nothing to transcribe yet, but don't let it pile up.
        return length - int(tail_guard * RATE) if length >= chunk_max * RATE else None
    gaps = [(a["end"], b["start"]) for a, b in zip(stamps, stamps[1:])]
    if length - stamps[-1]["end"] >= (pause_min + tail_guard) * RATE:
        gaps.append((stamps[-1]["end"], length - int(tail_guard * RATE)))
    good = [(s, e) for s, e in gaps if e - s >= pause_min * RATE and (s + e) // 2 >= chunk_min * RATE
            and (s + e) // 2 <= chunk_max * RATE]
    if good:
        s, e = good[-1]
        return (s + e) // 2
    if length < chunk_max * RATE:
        return None
    inside = [(s, e) for s, e in gaps if (s + e) // 2 <= chunk_max * RATE]
    if inside:
        s, e = max(inside, key=lambda g: g[1] - g[0])
        return (s + e) // 2
    return int(chunk_max * RATE)


def _speech_stamps(audio: np.ndarray) -> list[dict]:
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    return get_speech_timestamps(audio, VadOptions(min_silence_duration_ms=250, speech_pad_ms=100))


class StreamingDictation:
    """Transcribes a Recorder's audio in pieces while it is still recording."""

    def __init__(self, engine: Engine, recorder: Recorder, model: str, beam_size: int = 5):
        self.engine = engine
        self.recorder = recorder
        self.model = model
        self.beam_size = beam_size
        self._done = 0                   # samples already transcribed
        self._segments = []
        self._languages: list[str] = []
        self._last_language: str | None = None
        self._stop = threading.Event()
        self._cancelled = False
        self._thread = threading.Thread(target=self._work, name="dictation-stream", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _prompt(self) -> str | None:
        # The end of what was said gives Whisper context (names, punctuation).
        text = " ".join(s.text for s in self._segments)[-200:]
        return text or None

    def _transcribe(self, audio: np.ndarray) -> None:
        if audio.size < RATE * 0.3:
            return
        result = self.engine.transcribe(audio, self.model, beam_size=self.beam_size, prompt=self._prompt(),
                                        previous=self._last_language)
        self._segments += result.segments
        self._languages += [s.language for s in result.segments if s.language]
        self._last_language = result.last_language or self._last_language

    def _work(self) -> None:
        while not self._stop.wait(POLL):
            pending = self.recorder.audio(self._done)
            try:
                cut = find_cut(_speech_stamps(pending), pending.size) if pending.size >= CHUNK_MIN * RATE else None
                if cut and not self._stop.is_set():
                    t0 = time.monotonic()
                    self._transcribe(pending[:cut])
                    self._done += cut
                    log.info("Early piece: %.1fs of audio in %.1fs", cut / RATE, time.monotonic() - t0)
            except Exception:  # noqa: BLE001 - the end of the dictation retries the rest
                log.exception("Early transcription failed")
                return

    def finish(self, audio: np.ndarray) -> Result:
        """`audio` is everything recorded; waits for the piece in progress and
        transcribes what is left."""
        self._stop.set()
        self._thread.join()
        self._transcribe(audio[self._done:])
        languages = self._languages
        main = max(set(languages), key=languages.count) if languages else (self._last_language or "")
        return Result(self._segments, main, self._last_language or main)

    def cancel(self) -> None:
        self._stop.set()
