"""transcribe — what is said in a window of the video, as timed lines.

The agent's other tools are visual only (clips are encoded without audio), so a
question decided by speech ("what did he say", "what made her turn around") could
only be guessed. This tool cuts the audio of [start, end] on the HOST with ffmpeg
(local source, or an HTTP range read of the S3/R2 source) and runs faster-whisper
on it, like LLM calls it never runs in the e2b sandbox.

Optional dependency: `uv sync --extra asr` (faster-whisper). The tool is registered
only when it is installed and `settings.enable_transcribe_tool` is on. The model is
downloaded on first use (settings.asr_model; `small` by default).
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import subprocess
import tempfile
import threading
from collections import OrderedDict
from typing import Dict, List, Optional, Tuple

from pydantic import BaseModel, Field

from ambient.config import settings

log = logging.getLogger(__name__)


class TranscribeTool(BaseModel):
    video_id: str = Field(description="The id of the video.")
    start_time: float = Field(description="Start of the window to transcribe, in seconds.")
    end_time: float = Field(description="End of the window to transcribe, in seconds. At most 10 minutes after start_time.")
    word_timestamps: bool = Field(
        default=False,
        description="Also return the time of each word. Use it to pin down exactly when something is said.",
    )


def asr_available() -> bool:
    """faster-whisper is installed (the `asr` extra)."""
    return importlib.util.find_spec("faster_whisper") is not None


# --- model, concurrency, cache -----------------------------------------------------

_MODEL = None
_MODEL_KEY: Optional[tuple] = None
_MODEL_LOCK = threading.Lock()
_SLOTS: Optional[threading.BoundedSemaphore] = None
_CACHE: "OrderedDict[tuple, str]" = OrderedDict()
_CACHE_LOCK = threading.Lock()
_CACHE_MAX = 256


def _slots() -> threading.BoundedSemaphore:
    # Tools run in worker threads with their own event loops, so the bound is a
    # thread primitive: at most asr_max_concurrency transcriptions use the CPU at once.
    global _SLOTS
    if _SLOTS is None:
        _SLOTS = threading.BoundedSemaphore(max(1, int(settings.asr_max_concurrency)))
    return _SLOTS


def _model():
    global _MODEL, _MODEL_KEY
    key = (settings.asr_model, settings.asr_compute_type, settings.asr_threads, settings.asr_model_dir)
    with _MODEL_LOCK:
        if _MODEL is None or _MODEL_KEY != key:
            from faster_whisper import WhisperModel

            _MODEL = WhisperModel(
                settings.asr_model, device="cpu", compute_type=settings.asr_compute_type,
                cpu_threads=int(settings.asr_threads or 0) or max(1, (os.cpu_count() or 4) // 2),
                download_root=settings.asr_model_dir or None,
            )
            _MODEL_KEY = key
    return _MODEL


def _cache_get(key: tuple) -> Optional[str]:
    with _CACHE_LOCK:
        if key in _CACHE:
            _CACHE.move_to_end(key)
            return _CACHE[key]
    return None


def _cache_put(key: tuple, value: str) -> None:
    with _CACHE_LOCK:
        _CACHE[key] = value
        _CACHE.move_to_end(key)
        while len(_CACHE) > _CACHE_MAX:
            _CACHE.popitem(last=False)


# --- audio ------------------------------------------------------------------------

def _source(video_id: str, video_path: Optional[str]) -> Tuple[List[str], str]:
    """(ffmpeg input flags, input) for the session's video, read on the host even
    when the session runs media in e2b: local file when present, else ranged S3."""
    if video_path:
        return [], video_path
    from ambient.tools.rangeproxy_video_tools import RangeProxyVideoFrameTools

    return RangeProxyVideoFrameTools(video_id)._input_spec()


def has_audio(flags: List[str], src: str) -> Optional[bool]:
    """True/False when ffprobe can tell, None when it can't read the source."""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", *flags, "-select_streams", "a",
             "-show_entries", "stream=index", "-of", "json", src],
            capture_output=True, timeout=60)
        if r.returncode != 0:
            return None
        return bool(json.loads(r.stdout.decode() or "{}").get("streams"))
    except Exception:  # noqa: BLE001
        return None


def _cut_audio(flags: List[str], src: str, start: float, dur: float, out: str) -> None:
    cmd = ["ffmpeg", "-nostdin", "-y", "-loglevel", "error", *flags,
           "-ss", f"{start:.3f}", "-i", src, "-t", f"{dur:.3f}",
           "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", out]
    r = subprocess.run(cmd, capture_output=True, timeout=600)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.decode("utf-8", "replace")[:300])


def _load_wav(path: str):
    """16 kHz mono 16-bit PCM WAV -> float32 array in [-1, 1]. Handing Whisper the
    samples directly avoids its PyAV-based loader, which breaks across PyAV versions
    (`open() got an unexpected keyword argument 'metadata_errors'`)."""
    import wave

    import numpy as np

    with wave.open(path, "rb") as w:
        if w.getsampwidth() != 2 or w.getnchannels() != 1:
            raise RuntimeError("expected 16-bit mono PCM")
        pcm = w.readframes(w.getnframes())
    return np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0


# --- formatting -------------------------------------------------------------------

def _unclear(seg) -> bool:
    return (getattr(seg, "no_speech_prob", 0.0) or 0.0) > 0.6 or (getattr(seg, "avg_logprob", 0.0) or 0.0) < -1.0


def format_transcript(segments, start: float, end: float, info, model_name: str,
                      words: bool) -> str:
    """Timed lines on the video's own clock: `[616.0–617.7] Wow, what a crowd`."""
    lang = getattr(info, "language", None)
    prob = getattr(info, "language_probability", None)
    head = (f"Transcript of {start:g}–{end:g} s (speech-to-text with Whisper '{model_name}'"
            + (f", language {lang}" + (f" p={prob:.2f}" if prob is not None else "") if lang else "")
            + "). Times are in the video's seconds. It can mishear words, names and numbers; "
              "lines marked (unclear) are low-confidence.")
    lines = []
    for seg in segments:
        text = (getattr(seg, "text", "") or "").strip()
        if not text:
            continue
        line = f"[{start + seg.start:.1f}–{start + seg.end:.1f}] {text}"
        if _unclear(seg):
            line += " (unclear)"
        if words and getattr(seg, "words", None):
            line += "\n    words: " + " ".join(
                f"{w.word.strip()}@{start + w.start:.2f}" for w in seg.words if w.word.strip())
        lines.append(line)
    if not lines:
        return (head + f"\nNo speech recognised between {start:g} and {end:g} s. The audio "
                "there may be music, noise or silence.")
    return head + "\n" + "\n".join(lines)


# --- whole video ------------------------------------------------------------------

def transcribe_full(path: str, model_name: Optional[str] = None, batch_size: int = 16) -> dict:
    """Transcribe a whole video's audio (blocking). Returns
    {"model", "language", "duration", "segments": [{"start", "end", "text"}]}, the
    shape stored on the file record as `transcript`. Uses Whisper's batched
    pipeline (voice-activity chunks decoded in parallel), which is several times
    faster than the windowed path on long videos. Videos without audio give no
    segments."""
    from faster_whisper import BatchedInferencePipeline, WhisperModel

    if has_audio([], path) is False:
        return {"model": model_name or settings.asr_model, "language": None,
                "duration": None, "segments": []}
    name = model_name or settings.asr_model
    model = WhisperModel(
        name, device="cpu", compute_type=settings.asr_compute_type,
        cpu_threads=int(settings.asr_threads or 0) or max(1, (os.cpu_count() or 4) // 2),
        download_root=settings.asr_model_dir or None)
    with tempfile.TemporaryDirectory(prefix="asr_full_") as tmp:
        wav = os.path.join(tmp, "a.wav")
        r = subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", path,
                            "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", wav],
                           capture_output=True, timeout=3600)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.decode("utf-8", "replace")[:300])
        audio = _load_wav(wav)
    segments, info = BatchedInferencePipeline(model).transcribe(
        audio, language=settings.asr_language or None, batch_size=batch_size,
        without_timestamps=False, condition_on_previous_text=False)
    segs = [{"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text.strip()}
            for s in segments if (s.text or "").strip()]
    return {"model": name, "language": getattr(info, "language", None),
            "duration": round(len(audio) / 16000.0, 2), "segments": segs}


def transcript_context_text(transcript: Optional[dict], max_chars: int) -> Optional[str]:
    """The whole-video transcript as one text block for the video context, cut at
    `max_chars` (the cut is stated, with where it falls)."""
    segs = (transcript or {}).get("segments") or []
    if not segs:
        return None
    head = ("Transcript of the video's whole audio track (speech-to-text with Whisper "
            f"'{transcript.get('model')}'; times in the video's seconds). It can mishear "
            "words, names and numbers, and it can merge or miss short lines. Use it to find "
            "where something is said, then check that moment with transcribe (a short "
            "window, word_timestamps=true) and the frames.")
    lines, used = [], len(head)
    cut_at = None
    for s in segs:
        line = f"[{s['start']:.1f}–{s['end']:.1f}] {s['text']}"
        if used + len(line) + 1 > max_chars:
            cut_at = s["start"]
            break
        lines.append(line)
        used += len(line) + 1
    text = head + "\n" + "\n".join(lines)
    if cut_at is not None:
        text += (f"\n[Transcript cut here to fit; it continues from {cut_at:.0f} s. Use "
                 "transcribe for anything later.]")
    return text


# --- tool -------------------------------------------------------------------------

def transcribe_window(video_id: str, start: float, end: float, words: bool = False,
                      video_path: Optional[str] = None) -> str:
    """Blocking: cut [start, end] and transcribe it. Returns the tool's text."""
    if not asr_available():
        return ("Speech-to-text is not installed on this server (install the `asr` "
                "extra: faster-whisper).")
    start = max(0.0, float(start))
    end = float(end)
    if end <= start:
        return f"Invalid window: end_time ({end:g}) must be after start_time ({start:g})."
    max_w = float(settings.asr_max_window_seconds)
    clipped = ""
    if end - start > max_w:
        end = start + max_w
        clipped = f" (window shortened to {max_w:g} s; call again for the rest)"

    flags, src = _source(video_id, video_path)
    key = (src, round(start, 2), round(end, 2), settings.asr_model, bool(words))
    cached = _cache_get(key)
    if cached is not None:
        return cached + clipped

    audio = has_audio(flags, src)
    if audio is False:
        return "This video has no audio track, so there is nothing to transcribe."

    with _slots():
        with tempfile.TemporaryDirectory(prefix="asr_") as tmp:
            wav = os.path.join(tmp, "a.wav")
            _cut_audio(flags, src, start, end - start, wav)
            model = _model()
            segments, info = model.transcribe(
                _load_wav(wav), language=settings.asr_language or None, beam_size=5,
                word_timestamps=bool(words), condition_on_previous_text=False,
                vad_filter=False)
            segments = list(segments)   # the generator does the decoding
    text = format_transcript(segments, start, end, info, settings.asr_model, bool(words))
    _cache_put(key, text)
    return text + clipped


async def transcribe(
    video_id: str,
    start_time: float,
    end_time: float,
    word_timestamps: bool = False,
    video_path: Optional[str] = None,
) -> Tuple[str, List[Dict]]:
    import asyncio

    print(f"[Tool call] transcribe: video_id: {video_id}, {start_time}-{end_time}, words={word_timestamps}")
    try:
        text = await asyncio.to_thread(transcribe_window, video_id, start_time, end_time,
                                       word_timestamps, video_path)
    except Exception as e:  # noqa: BLE001
        log.exception("transcribe failed")
        return f"Error transcribing {start_time}-{end_time} s: {e}", []
    return text, []


if __name__ == "__main__":
    # Precompute a whole-video transcript: python -m ambient.tools.transcribe VIDEO OUT.json [MODEL]
    import sys
    import time

    t0 = time.time()
    res = transcribe_full(sys.argv[1], sys.argv[3] if len(sys.argv) > 3 else None)
    res["seconds_taken"] = round(time.time() - t0, 1)
    with open(sys.argv[2], "w") as fh:
        json.dump(res, fh)
    print(f"{len(res['segments'])} segments, {res['duration']} s of audio, "
          f"{res['seconds_taken']} s to transcribe -> {sys.argv[2]}")
