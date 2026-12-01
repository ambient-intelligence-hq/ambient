"""grab_frames is the close-look tool: dense frames over a short window, each with
its time printed on it, and dark frames sent brightened.

The S-EMBER_9230 miss (how long did I point at the hat) came from the old tool:
6 frames at most, thinned unevenly from the window, no times on them, the same
pixels focus_clip had already sent, and a hand in an unlit stretch invisible.
"""
import asyncio
import base64
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from PIL import Image

import importlib

gf = importlib.import_module("ambient.tools.grab_frames")


class FrameRate(unittest.TestCase):
    def test_short_window_is_sampled_densely_up_to_the_source_rate(self):
        # 4 s of a 12 fps source: 5 fps -> 21 frames, end included, within 24.
        self.assertEqual(gf.frame_rate_for(293, 297, 12, 24), 5)
        # 1 s window: capped at the source's own rate.
        self.assertEqual(gf.frame_rate_for(10, 11, 12, 24), 12)

    def test_never_below_the_clip_rate(self):
        self.assertEqual(gf.frame_rate_for(0, 60, 30, 24), 2)

    def test_unknown_source_uses_a_moderate_default(self):
        self.assertEqual(gf.frame_rate_for(0, 1, None, 24), gf._DEFAULT_SOURCE_FPS)


def _jpeg(level: int) -> bytes:
    img = Image.new("RGB", (320, 180), (level, level, level))
    for x in range(200, 260):          # a slightly lighter "hand" in the dark
        for y in range(100, 170):
            img.putpixel((x, y), (level + 12, level + 8, level + 6))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95)
    return buf.getvalue()


class PrepareFrame(unittest.TestCase):
    def test_dark_frame_is_brightened_and_labelled(self):
        out, luma, bright = gf.prepare_frame(_jpeg(20), 295.5, 60)
        self.assertTrue(bright)
        self.assertLess(luma, 60)
        img = Image.open(io.BytesIO(out)).convert("L")
        # The hidden shape now stands out from its surroundings.
        self.assertGreater(img.getpixel((230, 135)) - img.getpixel((100, 135)), 25)
        # Label box in the top-left corner (black box, yellow text).
        self.assertLess(img.getpixel((3, 3)), 30)

    def test_normal_frame_is_only_labelled(self):
        out, luma, bright = gf.prepare_frame(_jpeg(120), 12.0, 60)
        self.assertFalse(bright)
        img = Image.open(io.BytesIO(out)).convert("L")
        self.assertAlmostEqual(img.getpixel((100, 135)), 120, delta=6)


@unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
class EndToEnd(unittest.TestCase):
    """Real decode through the host range proxy on a synthetic 12 fps video whose
    last second is dark."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.path = os.path.join(cls.dir, "clip.mp4")
        subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
             "testsrc2=size=320x180:rate=12:duration=6", "-vf",
             "eq=brightness=-0.75:enable='gte(t,4)'", "-pix_fmt", "yuv420p", cls.path],
            check=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def test_window_is_dense_timed_and_brightened(self):
        with mock.patch.object(gf, "get_model_modalities", lambda _m: [gf.model_modalities.IMAGE]):
            text, blocks = asyncio.run(gf.grab_frames("clip", 1.0, 5.0, video_path=self.path))
        # 4 s at 5 fps, both ends included.
        self.assertEqual(len(blocks), 21)
        self.assertIn("one every 0.2 s", text)
        self.assertIn("1.00, 1.20", text)
        self.assertIn("5.00", text)
        self.assertIn("brightened", text)
        self.assertIn("4.00", text.split("sent brightened")[1])
        last = Image.open(io.BytesIO(base64.b64decode(
            blocks[-1]["image_url"]["url"].split(",", 1)[1])))
        self.assertGreater(sum(last.convert("L").get_flattened_data()) / (last.width * last.height), 40)


class HostedFrames(unittest.TestCase):
    """e2b returns presigned frame URLs; they are fetched and labelled like local ones."""

    def test_hosted_frame_is_fetched_labelled_and_inlined(self):
        from types import SimpleNamespace
        jpg = _jpeg(20)

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        frame = SimpleNamespace(frame_url="https://r2.example/f.jpg?sig=1", frame_file_path="", timestamp=12.5)

        class Tools:
            def fetch_frames(self, fps, start, end, max_frames):
                return [frame]

        with mock.patch("urllib.request.urlopen", lambda url, timeout=30: Resp(jpg)), \
                mock.patch.object(gf, "resolve_video_tools", lambda *a, **k: Tools()), \
                mock.patch.object(gf, "_source_fps", lambda *a: None), \
                mock.patch.object(gf, "get_model_modalities", lambda _m: [gf.model_modalities.IMAGE]):
            text, blocks = asyncio.run(gf.grab_frames("v", 12.0, 13.0))
        self.assertTrue(blocks[0]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        self.assertIn("12.50", text)
        self.assertIn("brightened", text)


if __name__ == "__main__":
    unittest.main()
