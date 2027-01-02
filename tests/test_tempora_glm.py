"""The tempora_glm segmenter: request building, voting, windows, retries, the task
line and its settings. No network: the model call is replaced."""
import asyncio
import importlib.util
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from ambient.config import settings
from ambient.index import task_line
from ambient.index.segmenters import tempora_sheets as sheets
from ambient.index.segmenters.tempora_glm import TemporaGLMSegmenter, _Busy, _worth_retrying, available
from ambient.index.types import IndexConfig

HAVE_AV = importlib.util.find_spec("av") is not None and shutil.which("ffmpeg") is not None


def _info(n=1800, rate=30.0, w=1920, h=1080):
    """A probe result for n frames at `rate`, pts in 1/90000 s like an MP4."""
    step = int(90000 / rate)
    return {"pts": [i * step for i in range(n)], "time_base": 1 / 90000, "tb": (1, 90000), "rate": rate, "w": w, "h": h}


class TestSheets(unittest.TestCase):
    def test_tile_sizes_match_training(self):
        self.assertEqual(sheets.frame_size(320, 180), (308, 168))
        self.assertEqual(sheets.frame_size(640, 480), (364, 280))
        self.assertEqual(sheets.frame_size(1280, 720), (448, 252))
        self.assertEqual(sheets.frame_size(1920, 1080), (448, 252))

    def test_layout_drops_frames_not_tile_size(self):
        self.assertEqual(sheets.sheet_layout(180, 1920, 1080), (180, 2, 1, 448, 252))     # 60 s: 90 images
        # 180 s of 720p wants 540 frames; the 54k budget allows 374, as 2x2 sheets.
        n, cols, rows, tw, th = sheets.sheet_layout(540, 1280, 720)
        self.assertEqual((n, cols, rows, tw, th), (374, 2, 2, 448, 252))
        self.assertLessEqual(-(-n // (cols * rows)), sheets.MAX_IMAGES)
        self.assertEqual(sheets.sheet_layout(540, 320, 180)[:3], (540, 3, 2))             # small frames keep 3 fps

    def test_window_fits_one_request_at_full_tiles(self):
        self.assertEqual(sheets.sheet_layout(360, 1920, 1080)[0], 360)           # 120 s keeps 3 fps
        n, cols, rows, tw, th = sheets.sheet_layout(int(sheets.WINDOW_S * sheets.FPS), 1920, 1080)
        self.assertEqual((tw, th), (448, 252))                                    # tiles stay full size
        self.assertGreaterEqual(n / sheets.WINDOW_S, 2.0)                         # about 2.1 fps
        self.assertLessEqual(-(-n // (cols * rows)), sheets.MAX_IMAGES)

    def test_instruction_wording(self):
        text = sheets.instruction("  Wash   the dishes ", ("description",))
        self.assertTrue(text.startswith("Instruction:\n- Segment only completed robot manipulation events"))
        self.assertIn("\nTask: Wash the dishes\nmetadata_fields: [\"description\"]\n", text)
        self.assertTrue(text.endswith('Return JSON: {"chunks":[{"start":sec,"end":sec,"label":...}]}'))
        self.assertNotIn("Task:", sheets.instruction(None))
        self.assertNotIn("Task:", sheets.instruction("   "))
        self.assertIn("\nTask: 7\n", sheets.instruction(7))                 # a video's own task may not be text
        self.assertIn("metadata_fields: []", sheets.instruction(None))

    def test_return_to_rest_wording(self):
        trained = sheets.instruction("Sort the cups.", ("description",))
        asked = sheets.instruction("Sort the cups.", ("description",), report_return=True)
        self.assertIn("- Do not split approach, grasp adjustment, small repositioning, and retreat unless", trained)
        self.assertNotIn("return to its rest position", trained)                 # off: the trained wording, untouched
        self.assertIn("\nTask: Sort the cups.\n", trained)
        self.assertNotIn("and retreat", asked)
        self.assertIn("- Do not split approach, grasp adjustment and small repositioning unless the world state changes.\n"
                      "- Segment the arm's return to its rest position as its own event.\n", asked)
        self.assertIn("\nTask: Sort the cups, then return the arm to its rest position if it does\n", asked)
        # Everything else is the same text, line for line.
        self.assertEqual(len(asked.splitlines()), len(trained.splitlines()) + 1)
        self.assertEqual(asked.splitlines()[-2:], trained.splitlines()[-2:])
        # No task to end: the ending is the task line (the rule alone seldom gets the return).
        for none in (None, "", "   "):
            no_task = sheets.instruction(none, report_return=True)
            self.assertIn("\nTask: Return the arm to its rest position if it does\nmetadata_fields: []\n", no_task)
            self.assertIn("return to its rest position as its own event", no_task)
        self.assertNotIn("Task:", sheets.instruction(None))                      # off: still no task line

    def test_content_markers(self):
        c = sheets.build_content([(0.0, 0.0, b"a"), (0.3, 0.7, b"b")], "go")
        self.assertEqual([p.get("text") for p in c if p["type"] == "text"],
                         ["<0.0 seconds>", "<0.3 to 0.7 seconds>", "go"])
        self.assertTrue(c[1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))

    def test_pick_frames_whole_window_and_shift(self):
        info = _info()                                             # 60 s at 30 fps
        want, lay, first = sheets.pick_frames(info)
        self.assertEqual((len(want), lay[0], first), (180, 180, 0))
        self.assertEqual(want[0], 0)
        self.assertEqual(want[-1], info["pts"][-1])
        shifted, _, _ = sheets.pick_frames(info, shift=3)
        self.assertEqual(shifted[0], info["pts"][3])               # every pick moves by 3 source frames
        self.assertEqual(shifted[-1], info["pts"][-1])             # clipped at the end
        win, lay, first = sheets.pick_frames(_info(n=9000), 100.0, 220.0)   # a 120 s window of 5 minutes
        self.assertEqual(first, 100 * 90000)
        self.assertEqual(lay[0], 360)
        self.assertTrue(all(100 * 90000 <= p < 220 * 90000 for p in win))
        with self.assertRaises(sheets.NoFrames):
            sheets.pick_frames(info, 500.0, 600.0)
        self.assertAlmostEqual(sheets.picture_seconds(info), 60.0, places=3)
        self.assertEqual(sheets.picture_seconds({**info, "pts": []}), 0.0)

    def test_parse_chunks(self):
        ok = sheets.parse_chunks('</think>{"chunks":[{"start":0,"end":2.5,"label":"Pick cup"},{"start":3,"end":3,"label":"x"},'
                                 '{"start":"a","end":1}]} trailing')
        self.assertEqual(ok, [{"start": 0.0, "end": 2.5, "label": "Pick cup"}])
        self.assertIsNone(sheets.parse_chunks('{"chunks":[{"start":0,"end":2.5,"label":"Pick'))
        self.assertIsNone(sheets.parse_chunks("no json"))
        self.assertIsNone(sheets.parse_chunks('{"segments": []}'))
        self.assertEqual(sheets.parse_chunks('{"chunks": []}'), [])        # nothing to segment is an answer
        cut = '{"chunks":[{"start":0,"end":2,"label":"Pick cup"},{"start":2,"end":5,"label":"Place cup"},{"start":5,"end":7,"la'
        self.assertIsNone(sheets.parse_chunks(cut))
        self.assertEqual([c["label"] for c in sheets.parse_chunks(cut, cut_off=True)], ["Pick cup", "Place cup"])
        self.assertIsNone(sheets.parse_chunks('{"chunks":[{"start":0,"en', cut_off=True))

    def test_vote(self):
        a = [{"start": 0, "end": 5, "label": "Rinse the red container"}, {"start": 5, "end": 9, "label": "Place the red container on the rack"},
             {"start": 9, "end": 12, "label": "Rinse the plate"}]
        b = [{"start": 0, "end": 5.2, "label": "Rinse the metallic flask"}, {"start": 5.2, "end": 12, "label": "Place the red container on the rack"}]
        c = [{"start": 0, "end": 4.9, "label": "Rinse the red container", "description": "d"},
             {"start": 4.9, "end": 9.1, "label": "Place the container on the rack"}, {"start": 9.1, "end": 12, "label": "Rinse the grey plate"}]
        out = sheets.vote([a, b, c])
        self.assertEqual([(s["start"], s["end"]) for s in out], [(0, 5.0), (5.0, 9.1), (9.1, 12)])   # medians; the cut near 9 has two votes
        self.assertEqual(out[0]["label"], "Rinse the red container")                                  # two of three agree
        self.assertIn("plate", out[2]["label"])
        self.assertEqual(sheets.vote([a]), a)
        self.assertEqual(sheets.vote([a, []]), a)
        self.assertEqual(sheets.vote([]), [])
        # A cut only one run makes is dropped.
        lone = sheets.vote([a, [{"start": 0, "end": 12, "label": "Wash up"}], [{"start": 0, "end": 12, "label": "Wash up"}]])
        self.assertEqual(len(lone), 1)

    @unittest.skipUnless(HAVE_AV, "needs PyAV and ffmpeg")
    def test_request_from_a_real_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "v.mp4")
            subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                            "testsrc=size=320x180:rate=30:duration=6", "-pix_fmt", "yuv420p", path], check=True)
            info = sheets.probe(path)
            self.assertEqual((len(info["pts"]), info["w"], info["h"]), (180, 320, 180))
            content, clock = sheets.request_content(path, info, task="Test", fields=("description",))
            self.assertEqual(clock, 0.0)
            images = [p for p in content if p["type"] == "image_url"]
            self.assertEqual(len(images), 18)                                  # 6 s at 3 fps, one tile per image
            self.assertEqual(content[0]["text"], "<0.0 seconds>")
            self.assertEqual(content[-3]["text"], "<6.0 seconds>")
            self.assertIn("Task: Test", content[-1]["text"])
            from io import BytesIO
            import base64
            from PIL import Image
            img = Image.open(BytesIO(base64.b64decode(images[0]["image_url"]["url"].split(",", 1)[1])))
            self.assertEqual((img.size, img.format), ((308, 168), "JPEG"))
            # A window counts its times from its own first frame.
            win, clock = sheets.request_content(path, info, start=2.0, end=5.0)
            self.assertAlmostEqual(clock, 2.0, places=3)
            self.assertEqual(win[0]["text"], "<0.0 seconds>")
            self.assertEqual(len([p for p in win if p["type"] == "image_url"]), 8)   # 9 frames wanted, made even
            # A shifted run shows later frames of the same clip.
            self.assertEqual(sheets.request_content(path, info, shift=3)[0][0]["text"], "<0.1 seconds>")
            # Frames are shrunk to tile size as they are decoded, never all held at source size,
            # and the sheets come out the same as from full-size frames.
            want, (_, cols, rows, tw, th), first = sheets.pick_frames(info)
            small = sheets.decode(path, want, first, info["tb"], (tw, th))
            self.assertEqual({img.size for _, img in small}, {(308, 168)})
            import av
            with av.open(path) as c:
                full = [(round(float(f.pts) * info["tb"][0] / info["tb"][1], 1), f.to_image())
                        for f in c.decode(c.streams.video[0]) if f.pts in set(want)]
            self.assertEqual([sheets.jpeg(x[2]) for x in sheets.make_sheets(full, cols, rows, tw, th)],
                             [sheets.jpeg(x[2]) for x in sheets.make_sheets(small, cols, rows, tw, th)])

    @unittest.skipUnless(HAVE_AV, "needs PyAV and ffmpeg")
    def test_one_decode_builds_each_runs_request_exactly(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "v.mp4")
            subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                            "testsrc=size=320x180:rate=30:duration=8", "-pix_fmt", "yuv420p", path], check=True)
            info = sheets.probe(path)
            for start, end in ((None, None), (2.0, 7.0)):
                both = sheets.request_contents(path, info, start=start, end=end, shifts=(0, 3, 6), task="Cups")
                self.assertEqual(both, [sheets.request_content(path, info, start=start, end=end, shift=k, task="Cups")
                                        for k in (0, 3, 6)])              # byte for byte, clock included
            decoded = []
            real = sheets._iter_frames

            def counting(*a, **k):
                decoded.append(1)
                return real(*a, **k)

            with mock.patch.object(sheets, "_iter_frames", counting):
                sheets.request_contents(path, info, shifts=(0, 3, 6))
            self.assertEqual(len(decoded), 1)                                  # one pass over the video
            with self.assertRaises(sheets.NoFrames):
                sheets.request_contents(path, info, start=50.0, end=60.0, shifts=(0, 3))

    def test_font_ships_with_the_package(self):
        self.assertTrue(os.path.exists(sheets.FONT))


class TestSegmenter(unittest.IsolatedAsyncioTestCase):
    def _seg(self, **kw):
        return TemporaGLMSegmenter(model="m", api_key="k", base_url="https://x.example/v1/", **kw)

    async def _run(self, seg, duration, answers=None, task=None, info=None, clock=None):
        """answers: {"<start>-<shift>": chunks | Exception}; clock: {start: seconds the window's first frame is at}."""
        calls, decodes = [], []
        self.decodes = decodes

        def fake_content(path, info, *, start=None, end=None, shift=0, task=None, fields=(), report_return=False):
            calls.append({"start": start, "end": end, "shift": shift, "task": task, "fields": tuple(fields)})
            self.report_return_sent = report_return
            if (answers or {}).get(f"{start}-{shift}") == "no frames":
                raise sheets.NoFrames("no frames")
            return [{"type": "text", "text": f"{start}-{shift}"}], (clock or {}).get(start, start or 0.0)

        def fake_contents(path, info, *, start=None, end=None, shifts=(0,), task=None, fields=(), report_return=False):
            decodes.append(start)                                     # one decode per window, for all its runs
            return [fake_content(path, info, start=start, end=end, shift=s, task=task, fields=fields,
                                 report_return=report_return) for s in shifts]

        async def fake_ask(content):
            a = (answers or {}).get(content[0]["text"])
            if isinstance(a, Exception):
                raise a
            return a if a is not None else [{"start": 0.0, "end": 50.0, "label": "Pick cup", "description": "A hand picks a cup."},
                                            {"start": 50.0, "end": 100.0, "label": "Place cup"}]

        with mock.patch("ambient.index.media.local_source", lambda vid: "/fake.mp4"), \
             mock.patch.object(sheets, "probe", lambda p: info or _info(n=int(duration * 30))), \
             mock.patch.object(sheets, "request_contents", fake_contents), \
             mock.patch.object(seg, "_ask", fake_ask):
            return await seg.segment("v", duration_s=duration, instruction="a collection's own wording", task=task), calls

    async def test_one_clip_one_request(self):
        seg = self._seg()
        out, calls = await self._run(seg, 100.0, task="Cups")
        self.assertEqual(calls, [{"start": None, "end": None, "shift": 0, "task": "Cups", "fields": ("description",)}])
        self.assertEqual([(s.start, s.end, s.label) for s in out], [(0.0, 50.0, "Pick cup"), (50.0, 100.0, "Place cup")])
        self.assertEqual(out[0].caption, "A hand picks a cup.")       # the description is the caption
        self.assertIsNone(out[1].caption)
        self.assertTrue(seg.provides_captions)

    async def test_asks_for_the_return_unless_turned_off(self):
        await self._run(self._seg(), 60.0)
        self.assertTrue(self.report_return_sent)
        await self._run(self._seg(report_return=False), 60.0)
        self.assertFalse(self.report_return_sent)

    def test_which_failures_are_retried(self):
        self.assertTrue(_worth_retrying(429, ""))
        self.assertTrue(_worth_retrying(503, "busy"))
        self.assertTrue(_worth_retrying(400, '{"error":{"message":"Native multimodal prefill failed"}}'))
        self.assertFalse(_worth_retrying(400, '{"error":{"message":"too many images"}}'))
        self.assertFalse(_worth_retrying(401, "bad key"))
        self.assertFalse(_worth_retrying(404, "Model not found"))

    async def test_long_video_is_windowed_and_offset(self):
        seg = self._seg()
        out, calls = await self._run(seg, 300.0)
        self.assertEqual([(c["start"], c["end"]) for c in calls], [(0.0, 180.0), (160.0, 300.0)])
        self.assertEqual(out[0].start, 0.0)
        self.assertEqual(max(s.end for s in out), 260.0)              # the last window's 0-100 s, offset by its start
        self.assertEqual(sorted(s.start for s in out), [s.start for s in out])

    async def test_votes_send_shifted_runs(self):
        seg = self._seg(votes=3)
        answers = {"None-3": [{"start": 0.0, "end": 49.0, "label": "Pick mug"}, {"start": 49.0, "end": 100.0, "label": "Place cup"}]}
        out, calls = await self._run(seg, 100.0, answers=answers)
        self.assertEqual(sorted(c["shift"] for c in calls), [0, 3, 6])         # 0, 0.1 and 0.2 s at 30 fps
        self.assertEqual(self.decodes, [None])                                  # the three runs share one decode
        self.assertEqual([s.label for s in out], ["Pick cup", "Place cup"])    # two of three runs say cup
        self.assertEqual(self._seg(votes=9).votes, 3)
        self.assertEqual(self._seg(votes=0).votes, 1)

    async def test_a_failed_run_does_not_lose_the_other_answers(self):
        seg = self._seg(votes=3)
        out, calls = await self._run(seg, 100.0, answers={"None-6": RuntimeError("429 three times")})
        self.assertEqual(len(calls), 3)
        self.assertEqual([s.label for s in out], ["Pick cup", "Place cup"])    # one surviving answer, unvoted
        self.assertEqual(seg.timings["failed_runs"], 1)
        with self.assertRaises(RuntimeError):                                  # no answer at all is still a failure
            await self._run(self._seg(votes=3), 100.0, answers={f"None-{k}": RuntimeError("down") for k in (0, 3, 6)})
        with self.assertRaises(RuntimeError):
            await self._run(self._seg(), 100.0, answers={"None-0": RuntimeError("down")})

    async def test_window_clock_starts_at_its_first_frame(self):
        # A still stretch: the second window's first frame is 8 s after the window starts.
        out, _ = await self._run(self._seg(), 300.0, clock={160.0: 168.0},
                                 answers={"160.0-0": [{"start": 5.0, "end": 60.0, "label": "Scroll the page"},
                                                      {"start": 60.0, "end": 110.0, "label": "Close the tab"}]})
        self.assertIn((173.0, "Scroll the page"), [(s.start, s.label) for s in out])   # 168 + 5, not 160 + 5

    async def test_windows_cover_the_picture_and_skip_empty_stretches(self):
        # The picture is 190 s under a 300 s container: two windows, none for the audio-only tail.
        out, calls = await self._run(self._seg(), 300.0, info=_info(n=190 * 30))
        self.assertEqual([(c["start"], c["end"]) for c in calls], [(0.0, 180.0), (160.0, 190.0)])
        self.assertLessEqual(max(s.end for s in out), 260.0)      # no window past the picture
        # A window with no frames in it has nothing to segment; the others are kept.
        out, calls = await self._run(self._seg(), 300.0, answers={"160.0-0": "no frames"})
        self.assertEqual(len(calls), 2)
        self.assertTrue(out)
        self.assertEqual(await self._run(self._seg(), 100.0, answers={"None-0": "no frames"}), ([], mock.ANY))

    async def test_short_tail_joins_the_last_segment(self):
        # The model stops at its last frame (100.0); the container says 100.8.
        out, _ = await self._run(self._seg(), 100.8, info=_info(n=3000))
        self.assertEqual(out[-1].end, 100.8)
        out, _ = await self._run(self._seg(), 110.0, info=_info(n=3000))       # a long audio-only tail is left alone
        self.assertEqual(out[-1].end, 100.0)

    async def test_without_caption_field_asks_for_labels_only(self):
        seg = self._seg(describe=False)
        _, calls = await self._run(seg, 60.0)
        self.assertEqual(calls[0]["fields"], ())
        self.assertFalse(seg.provides_captions)

    async def test_bad_json_and_busy_are_retried(self):
        seg = self._seg()
        replies = iter([('{"chunks":[{"start":0,"end":5,"label":"Pick', "stop"), _Busy("503: busy"),
                        ('{"chunks":[{"start":0,"end":5,"label":"Pick cup"}]}', "stop")])
        bodies = []

        async def fake_post(body):
            bodies.append(body)
            r = next(replies)
            if isinstance(r, Exception):
                raise r
            return r

        with mock.patch.object(seg, "_post", fake_post), mock.patch.object(asyncio, "sleep", mock.AsyncMock()):
            chunks = await seg._ask([{"type": "text", "text": "x"}])
        self.assertEqual(chunks, [{"start": 0.0, "end": 5.0, "label": "Pick cup"}])
        self.assertEqual((seg.timings["calls"], seg.timings["retries"]), (3, 2))
        body = bodies[0]
        self.assertEqual((body["temperature"], body["max_tokens"], body["model"]), (0, 4096, "m"))
        self.assertEqual([m["role"] for m in body["messages"]], ["user"])       # no system message: the template adds it

    async def test_gives_up_after_its_attempts(self):
        seg = self._seg(attempts=2)

        async def fake_post(body):
            return "not json", "stop"

        with mock.patch.object(seg, "_post", fake_post):
            with self.assertRaises(RuntimeError) as cm:
                await seg._ask([])
        self.assertIn("not the JSON asked for", str(cm.exception))

    async def test_answers_that_would_repeat_are_not_asked_for_again(self):
        async def ask(reply):
            seg = self._seg()
            with mock.patch.object(seg, "_post", mock.AsyncMock(return_value=reply)):
                try:
                    return await seg._ask([]), seg.timings["calls"]
                except RuntimeError as exc:
                    return str(exc), seg.timings["calls"]

        self.assertEqual(await ask(('{"chunks": []}', "stop")), ([], 1))               # nothing to segment
        cut = '{"chunks":[{"start":0,"end":2,"label":"Pick cup"},{"start":2,"end":5,"la'
        chunks, calls = await ask((cut, "length"))
        self.assertEqual(([c["label"] for c in chunks], calls), (["Pick cup"], 1))      # its complete chunks, one call
        message, calls = await ask(('{"chunks":[{"start":0,"en', "length"))
        self.assertEqual(calls, 1)
        self.assertIn("ran out of tokens", message)

    async def test_needs_the_file_and_its_settings(self):
        with mock.patch("ambient.index.media.local_source", lambda vid: None):
            with self.assertRaises(RuntimeError):
                await self._seg().segment("v", duration_s=10)
        with self.assertRaises(ValueError):
            TemporaGLMSegmenter(model="", api_key="k", base_url="https://x.example")


class TestTaskLine(unittest.IsolatedAsyncioTestCase):
    def test_default_mode_per_segmenter(self):
        self.assertEqual(task_line.mode_for("tempora_glm", None), "auto")
        self.assertEqual(task_line.mode_for("tempora_modal", None), "metadata")
        self.assertEqual(task_line.mode_for("tempora_glm", "off"), "off")
        self.assertEqual(task_line.mode_for("vlm", "auto"), "auto")
        self.assertEqual(task_line.mode_for("vlm", "nonsense"), "metadata")

    async def test_resolve(self):
        written = mock.AsyncMock(return_value="Wash the dishes")
        with mock.patch.object(task_line, "write_task", written):
            r = task_line.resolve
            long_task = "Sort the cups by colour, " * 20                    # 480 characters
            for segmenter in ("tempora_glm", "tempora_modal", "vlm"):
                self.assertEqual(await r("v", 60, segmenter=segmenter, configured=None, metadata_task=long_task),
                                 (long_task, "metadata"))                  # the video's own task is not cut or changed
            self.assertEqual(await r("v", 60, segmenter="tempora_modal", configured=None, metadata_task="   "),
                             (None, "none"))
            written.assert_not_awaited()                                   # the video's own task wins
            self.assertEqual(await r("v", 60, segmenter="tempora_glm", configured=None, metadata_task=None),
                             ("Wash the dishes", "written"))
            self.assertEqual(await r("v", 60, segmenter="tempora_glm", configured="off", metadata_task="Sort cups"),
                             (None, "none"))
            self.assertEqual(await r("v", 60, segmenter="tempora_modal", configured=None, metadata_task=None),
                             (None, "none"))                               # other segmenters keep the old behaviour
            written.return_value = None
            self.assertEqual(await r("v", 60, segmenter="tempora_glm", configured="auto", metadata_task=""),
                             (None, "none"))

    def test_task_line_from_metadata_fields(self):
        f = task_line.from_metadata
        meta = {"task": "Make and shape dough", "task_title": "Make and shape dough",
                "task_instructions": "Mix, knead and shape the dough by hand. Stop before the oven. "
                                     "Record with your phone turned sideways (landscape), both hands in view."}
        self.assertEqual(f(meta, ["task", "task_instructions"]),
                         "Make and shape dough: mix, knead and shape the dough by hand. Stop before the oven.")
        self.assertEqual(f(meta, ["task_title", "task", "task_instructions"]), f(meta, ["task", "task_instructions"]))
        self.assertEqual(f(meta, None), "Make and shape dough")             # no fields: the video's task, unchanged
        self.assertEqual(f({"task": "Record a voice memo"}, ["task"]), "Record a voice memo")   # that is the task
        self.assertEqual(f({"task": "Swap RAM", "task_instructions": "RAM goes in slot 2."}, ["task", "task_instructions"]),
                         "Swap RAM: RAM goes in slot 2.")                  # an acronym keeps its capitals
        self.assertEqual(f({"tasks": ["", "Fold towels"]}, ["tasks"]), "Fold towels")
        self.assertIsNone(f({"task": "Fold towels"}, ["task_instructions"]))

    async def test_write_task_asks_the_caption_model_and_survives_failure(self):
        frames = [mock.Mock(frame_url="data:image/jpeg;base64,AA", frame_file_path=None, timestamp=1.0)]
        chat = mock.AsyncMock(return_value={"task": "  Fold the   laundry " + "x" * 400})
        with mock.patch("ambient.index.media.sample_frames", mock.AsyncMock(return_value=frames)), \
             mock.patch("ambient.index.llm.chat_json", chat):
            task = await task_line.write_task("v", 60.0)
        self.assertTrue(task.startswith("Fold the laundry"))
        self.assertLessEqual(len(task), task_line.MAX_CHARS)
        self.assertEqual(chat.await_args.kwargs["content"][1]["type"], "image_url")
        with mock.patch("ambient.index.media.sample_frames", mock.AsyncMock(side_effect=RuntimeError("no frames"))):
            self.assertIsNone(await task_line.write_task("v", 60.0))


class TestSettings(unittest.TestCase):
    def test_capabilities_and_builder(self):
        from ambient.index import registry
        with mock.patch.object(settings, "tempora_glm_model", None):
            entry = next(s for s in registry.capabilities()["segmenters"] if s["id"] == "tempora_glm")
            self.assertFalse(entry["available"])
            self.assertIn("TEMPORA_GLM_MODEL", entry["reason"])
        with mock.patch.object(settings, "tempora_glm_model", "accounts/a/models/m"), \
             mock.patch.object(settings, "tempora_glm_api_key", "k"):
            caps = registry.capabilities()
            entry = next(s for s in caps["segmenters"] if s["id"] == "tempora_glm")
            self.assertEqual(entry["available"], available() is None)
            self.assertEqual((entry["default_task"], entry["votes"], entry["fixed_instruction"]), ("auto", [1, 3], True))
            self.assertEqual(next(s for s in caps["segmenters"] if s["id"] == "tempora_modal")["default_task"], "metadata")
            self.assertEqual(caps["segment_task_modes"], ["off", "metadata", "auto"])
            seg = registry.build_segmenter(IndexConfig(segmenter="tempora_glm", segment_votes=3,
                                                       segment_fields=("label",)))
            self.assertEqual((seg.model, seg.votes, seg.describe), ("accounts/a/models/m", 3, False))
            self.assertTrue(seg.report_return)                                 # the default
            self.assertTrue(entry["can_report_return"])
            off = registry.build_segmenter(IndexConfig(segmenter="tempora_glm", segment_return=False))
            self.assertFalse(off.report_return)
        self.assertIn("segment_task", registry.COLLECTION_INDEX_KEYS)
        self.assertIn("segment_votes", registry.INGEST_OVERRIDE_KEYS)
        self.assertIn("segment_return", registry.COLLECTION_INDEX_KEYS)
        self.assertIn("segment_return", registry.INGEST_OVERRIDE_KEYS)
        self.assertTrue(registry.resolve_index_config({"index": {}}).segment_return)
        self.assertFalse(registry.resolve_index_config({"index": {"segment_return": False}}).segment_return)
        cfg = registry.resolve_index_config({"index": {"segmenter": "tempora_glm", "segment_votes": 3, "segment_task": "off"}})
        self.assertEqual((cfg.segmenter, cfg.segment_votes, cfg.segment_task), ("tempora_glm", 3, "off"))
        self.assertEqual(IndexConfig.from_dict(cfg.to_dict()), cfg)

    def test_collection_settings_are_checked(self):
        from fastapi import HTTPException
        from ambient.server.routes.index import _clean_index
        self.assertEqual(_clean_index({"segmenter": "tempora_glm", "segment_task": "auto", "segment_votes": 3})["segment_votes"], 3)
        from ambient.index.registry import check_index_values
        for bad in ({"segment_task": "always"}, {"segment_votes": 2}, {"segment_votes": True}, {"segment_votes": "3"},
                    {"segment_votes": "three"}, {"segment_votes": [3]}, {"segmenter": "nope"}, {"embedding_input": "video"},
                    {"segment_return": "no"}, {"segment_return": 0}, {"segment_task_fields": "task"},
                    {"segment_task_fields": []}, {"segment_task_fields": ["task", 3]},
                    {"segment_task_fields": ["a", "b", "c", "d", "e"]}, {"segment_task_fields": ["bad field"]}):
            with self.assertRaises(HTTPException):
                _clean_index(bad)
            self.assertIsNotNone(check_index_values(bad))                  # what a per-file override is checked with
        self.assertIsNone(check_index_values({"segmenter": "tempora_glm", "segment_votes": 3, "segment_task": "off",
                                              "segment_return": False,
                                              "segment_task_fields": ["task", "task_instructions"]}))
        cfg = IndexConfig.from_dict({"segment_task_fields": ["task", "task_instructions"]})
        self.assertEqual(cfg.segment_task_fields, ("task", "task_instructions"))
        self.assertEqual(IndexConfig.from_dict(cfg.to_dict()), cfg)
        self.assertIsNone(IndexConfig.from_dict({"segment_task_fields": []}).segment_task_fields)
        self.assertIsNone(check_index_values({}))

    def test_estimate_counts_votes_windows_and_the_task_call(self):
        from ambient.server.indexing import estimate
        with mock.patch.object(settings, "estimate_tempora_glm_usd_per_hour", 0.23):
            base = dict(segmenter="tempora_glm", transcribe=False, embedding_provider="hash", segment_task="off")
            one = estimate([60.0] * 60, IndexConfig(**base))                       # one hour, one window each
            three = estimate([60.0] * 60, IndexConfig(**base, segment_votes=3))
            self.assertAlmostEqual(one["breakdown"]["segment"], 0.23, places=2)
            self.assertAlmostEqual(three["breakdown"]["segment"], 0.69, places=2)
            self.assertIn("0.23 per hour of video, times 3 votes", three["assumptions"])
            long = estimate([3600.0], IndexConfig(**base))                         # overlapping windows cost more
            self.assertAlmostEqual(long["breakdown"]["segment"], 0.23 * 180 / 160, places=2)
            auto = estimate([60.0] * 60, IndexConfig(**{**base, "segment_task": None}))
            self.assertGreater(auto["breakdown"]["segment"], one["breakdown"]["segment"])
            # It captions, so the caption model's frames are not counted.
            fixed = estimate([60.0] * 60, IndexConfig(segmenter="fixed", transcribe=False, embedding_provider="hash"))
            self.assertLess(one["breakdown"]["caption"], fixed["breakdown"]["caption"])


class MemFiles:
    def __init__(self):
        self.rows = {}

    async def get(self, vid):
        return self.rows.get(vid)

    async def update(self, vid, changes):
        self.rows.setdefault(vid, {}).update(changes)
        return self.rows[vid]


class TestPipelineTask(unittest.IsolatedAsyncioTestCase):
    """The pipeline hands the segmenter the task and keeps one it had written."""

    async def _index(self, meta, cfg_kw=None, task="Wash the dishes"):
        from ambient.index import pipeline as pl
        from ambient.index.store.sqlite import SqliteSegmentIndex
        from ambient.index.types import Segment
        seen = {}

        class FakeSegmenter:
            name, provides_captions = "tempora_glm", True

            async def segment(self, video_id, *, duration_s, instruction=None, fields=(), thinking=False, task=None):
                seen["task"] = task
                return [Segment(start=0.0, end=duration_s, label="Wash", caption="A person washes a plate.")]

        class Cap:
            async def caption(self, *a, **k):
                return a[1]

            async def rollup(self, video_id, segments, duration_s, *, context=None):
                return [Segment(start=0.0, end=duration_s, level=2, label="Dishes", caption="Washing up.")]

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        index = SqliteSegmentIndex(os.path.join(tmp, "idx.sqlite"))
        await index.connect()
        self.addAsyncCleanup(index.close)
        await index.put_collection({"id": "col_t", "name": "t", "index": {}})
        files = MemFiles()
        cfg = IndexConfig(segmenter="tempora_glm", transcribe=False, embedding_provider="hash", embedding_model="hash",
                          embedding_dimensions=64, embedding_input="text", **(cfg_kw or {}))
        with mock.patch.object(pl, "build_segmenter", lambda c: FakeSegmenter()), \
             mock.patch.object(pl, "build_captioner", lambda: Cap()), \
             mock.patch.object(pl.media, "probe_duration", mock.AsyncMock(return_value=30.0)), \
             mock.patch.object(task_line, "write_task", mock.AsyncMock(return_value=task)):
            res = await pl.IndexPipeline(index, files).run("vid_t", cfg, collection_id="col_t", meta=meta)
        return seen, res

    async def test_written_task_is_sent_and_kept(self):
        seen, res = await self._index({})
        self.assertEqual(seen["task"], "Wash the dishes")
        self.assertEqual(res["index_segment_task"], "Wash the dishes")

    async def test_metadata_task_wins_and_off_sends_none(self):
        seen, res = await self._index({"task": "Sort the cups"})
        self.assertEqual(seen["task"], "Sort the cups")
        self.assertIsNone(res["index_segment_task"])                  # only a written task is recorded
        seen, res = await self._index({"task": "Sort the cups"}, {"segment_task": "off"})
        self.assertIsNone(seen["task"])

    async def test_task_line_is_made_of_the_chosen_fields(self):
        meta = {"task": "Prepare cappuccinos",
                "task_instructions": "Steam and pour the milk. Record with your phone turned sideways."}
        seen, _ = await self._index(meta, {"segment_task_fields": ("task", "task_instructions")})
        self.assertEqual(seen["task"], "Prepare cappuccinos: steam and pour the milk.")
        seen, _ = await self._index(meta)
        self.assertEqual(seen["task"], "Prepare cappuccinos")             # the default: the task alone


if __name__ == "__main__":
    unittest.main()
