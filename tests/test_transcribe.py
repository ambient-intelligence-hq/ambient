"""transcribe: speech-to-text for a window of the video.

Clips and frames carry no sound, so before this tool the agent guessed what was
said from gestures (Video-Index: ALLVB_17443 "What do you smell?", Video-MME-v2_2119
"Wow, what a crowd"; Claude Code answered both from a Whisper transcript).

Unit tests mock the Whisper model. The real-speech test runs only when
ASR_INTEGRATION=1, macOS `say` exists and faster-whisper is installed (it downloads
the `tiny.en` model on first run).
"""
import asyncio
import importlib
import os
import shutil
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

tr = importlib.import_module("ambient.tools.transcribe")
fm = importlib.import_module("ambient.fast_mode")


def _seg(start, end, text, no_speech=0.01, logprob=-0.2, words=None):
    return SimpleNamespace(start=start, end=end, text=text, no_speech_prob=no_speech,
                           avg_logprob=logprob, words=words)


INFO = SimpleNamespace(language="en", language_probability=0.98)


class Formatting(unittest.TestCase):
    def test_lines_are_on_the_videos_clock(self):
        out = tr.format_transcript([_seg(13.0, 14.7, " Wow, what a crowd.")], 603.0, 623.0,
                                   INFO, "small", False)
        self.assertIn("[616.0–617.7] Wow, what a crowd.", out)
        self.assertIn("language en", out)
        self.assertIn("can mishear", out)

    def test_low_confidence_lines_are_marked(self):
        out = tr.format_transcript([_seg(0, 1, "mumble", no_speech=0.9)], 10, 20, INFO, "small", False)
        self.assertIn("mumble (unclear)", out)

    def test_word_times(self):
        w = [SimpleNamespace(word=" What", start=0.5), SimpleNamespace(word=" do", start=0.8)]
        out = tr.format_transcript([_seg(0.4, 1.2, "What do", words=w)], 500, 510, INFO, "small", True)
        self.assertIn("words: What@500.50 do@500.80", out)

    def test_no_speech(self):
        out = tr.format_transcript([], 600, 615, INFO, "small", False)
        self.assertIn("No speech recognised between 600 and 615 s", out)
        self.assertIn("music, noise or silence", out)


def _make_video(path: str, audio: bool, seconds: int = 3) -> None:
    cmd = ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
           f"color=c=black:s=160x90:r=10:d={seconds}"]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", "-shortest"]
    cmd += ["-pix_fmt", "yuv420p", path]
    subprocess.run(cmd, check=True)


@unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
class Window(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.silent = os.path.join(cls.dir, "silent.mp4")
        cls.tone = os.path.join(cls.dir, "tone.mp4")
        _make_video(cls.silent, audio=False)
        _make_video(cls.tone, audio=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def setUp(self):
        tr._CACHE.clear()

    def test_not_installed(self):
        with mock.patch.object(tr, "asr_available", lambda: False):
            self.assertIn("not installed", tr.transcribe_window("v", 0, 2, video_path=self.tone))

    def test_video_without_audio(self):
        with mock.patch.object(tr, "asr_available", lambda: True):
            out = tr.transcribe_window("v", 0, 2, video_path=self.silent)
        self.assertIn("no audio track", out)

    def test_bad_window(self):
        with mock.patch.object(tr, "asr_available", lambda: True):
            self.assertIn("must be after", tr.transcribe_window("v", 5, 2, video_path=self.tone))

    def test_cuts_the_window_transcribes_once_and_caches(self):
        calls = []

        class FakeModel:
            def transcribe(self, audio, **kw):
                calls.append((len(audio), kw))
                return iter([_seg(0.2, 1.0, " hello")]), INFO

        with mock.patch.object(tr, "asr_available", lambda: True), \
                mock.patch.object(tr, "_model", lambda: FakeModel()):
            a = tr.transcribe_window("v", 1.0, 2.5, video_path=self.tone)
            b = tr.transcribe_window("v", 1.0, 2.5, video_path=self.tone)
        self.assertEqual(a, b)
        self.assertEqual(len(calls), 1)                # second call from the cache
        size, kw = calls[0]
        # The 1.5 s window arrives as 16 kHz mono samples.
        self.assertTrue(23_000 < size < 25_000, size)
        self.assertFalse(kw["condition_on_previous_text"])
        self.assertIn("[1.2–2.0] hello", a)

    def test_long_window_is_shortened(self):
        class FakeModel:
            def transcribe(self, wav, **kw):
                return iter([]), INFO

        with mock.patch.object(tr, "asr_available", lambda: True), \
                mock.patch.object(tr, "_model", lambda: FakeModel()), \
                mock.patch.object(tr.settings, "asr_max_window_seconds", 1.0):
            out = tr.transcribe_window("v", 0, 3, video_path=self.tone)
        self.assertIn("window shortened to 1 s", out)

    def test_probe_reports_audio(self):
        self.assertTrue(fm.probe_source_video(self.tone)["audio"])
        self.assertFalse(fm.probe_source_video(self.silent)["audio"])


class AudioNote(unittest.TestCase):
    def test_points_to_transcribe_when_there_is_sound(self):
        note = fm.audio_context_note({"audio": True}, True)
        self.assertIn("carry no sound", note)
        self.assertIn("transcribe", note)

    def test_says_it_cannot_hear_without_the_tool(self):
        self.assertIn("cannot hear", fm.audio_context_note({"audio": True}, False))

    def test_fast_mode_gets_no_tool_advice(self):
        note = fm.audio_context_note({"audio": True}, True, tools=False)
        self.assertNotIn("transcribe", note)
        self.assertIn("could not hear", note)

    def test_with_a_transcript_points_to_it(self):
        note = fm.audio_context_note({"audio": True}, True, has_transcript=True)
        self.assertIn("transcript below", note)
        self.assertNotIn("transcribe tool", note)

    def test_silent_and_unknown(self):
        self.assertEqual(fm.audio_context_note({"audio": False}, True), "The video has no audio track.")
        self.assertIsNone(fm.audio_context_note({"width": 10}, True))
        self.assertIsNone(fm.audio_context_note(None, True))


TRANSCRIPT = {"model": "small", "segments": [
    {"start": 499.4, "end": 501.0, "text": "Can I get two?"},
    {"start": 501.2, "end": 503.0, "text": "What do you smell?"},
    {"start": 503.1, "end": 505.6, "text": "I know my hair mist."},
]}


class WholeVideoTranscript(unittest.TestCase):
    def test_context_text(self):
        t = tr.transcript_context_text(TRANSCRIPT, 10_000)
        self.assertIn("whole audio track", t)
        self.assertIn("[501.2–503.0] What do you smell?", t)
        self.assertNotIn("cut here", t)

    def test_cut_is_stated(self):
        head = len(tr.transcript_context_text({"model": "m", "segments": TRANSCRIPT["segments"][:1]}, 10_000))
        t = tr.transcript_context_text(TRANSCRIPT, head + 30)
        self.assertIn("[499.4–501.0] Can I get two?", t)
        self.assertNotIn("smell", t)
        self.assertIn("continues from 501 s", t)

    def test_nothing_to_add(self):
        self.assertIsNone(tr.transcript_context_text(None, 1000))
        self.assertIsNone(tr.transcript_context_text({"segments": []}, 1000))

    def test_runner_appends_it_to_the_video_context(self):
        from ambient.server.runner import SessionRunner
        r = SimpleNamespace(session_id="ses_t")
        msg = {"role": "user", "content": [{"type": "text", "text": "Frames..."}]}
        SessionRunner._add_transcript(r, msg, {"transcript": TRANSCRIPT})
        self.assertEqual(len(msg["content"]), 2)
        self.assertIn("What do you smell?", msg["content"][-1]["text"])
        SessionRunner._add_transcript(r, msg, {})          # no transcript: unchanged
        self.assertEqual(len(msg["content"]), 2)

    def test_cli_puts_it_on_the_file_record(self):
        from ambient import cli

        async def go():
            with mock.patch("ambient.server.runner.SessionRunner.start_sandbox", new=mock.AsyncMock()):
                runner, _b, _sid = await cli._build_session(
                    video_id="vid_x", model="m", mode="agent", max_turns=5,
                    subtitles=None, duration=10.0, transcript=TRANSCRIPT)
            return await runner.store.get_file("vid_x")

        rec = asyncio.run(go())
        self.assertEqual(rec["transcript"]["segments"][1]["text"], "What do you smell?")


@unittest.skipUnless(os.environ.get("ASR_INTEGRATION") == "1" and shutil.which("say")
                     and shutil.which("ffmpeg") and tr.asr_available(),
                     "set ASR_INTEGRATION=1 (needs macOS say, ffmpeg, faster-whisper)")
class RealSpeech(unittest.TestCase):
    def test_hears_a_sentence_at_the_right_time(self):
        d = tempfile.mkdtemp()
        try:
            aiff, mp4 = os.path.join(d, "s.aiff"), os.path.join(d, "s.mp4")
            subprocess.run(["say", "-o", aiff, "Wow, what a crowd."], check=True)
            # 3 s of silence, then the sentence, on a black video track.
            subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                            "color=c=black:s=160x90:r=10:d=8", "-i", aiff, "-filter_complex",
                            "[1:a]adelay=3000|3000,apad[a]", "-map", "0:v", "-map", "[a]",
                            "-shortest", "-pix_fmt", "yuv420p", mp4], check=True)
            tr._CACHE.clear()
            with mock.patch.object(tr.settings, "asr_model", "tiny.en"):
                out = asyncio.run(tr.transcribe("v", 0, 8, True, video_path=mp4))[0]
            print(out)
            self.assertIn("crowd", out.lower())
            first = float(out.split("\n")[1].split("[")[1].split("–")[0])
            self.assertTrue(2.0 <= first <= 4.5, first)
            # Whole-file pass (batched pipeline) finds the same line.
            with mock.patch.object(tr.settings, "asr_model", "tiny.en"):
                full = tr.transcribe_full(mp4)
            print(full)
            self.assertTrue(any("crowd" in g["text"].lower() for g in full["segments"]))
            self.assertAlmostEqual(full["duration"], 8.0, delta=0.5)
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
