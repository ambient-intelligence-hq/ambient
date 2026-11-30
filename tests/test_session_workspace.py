"""Host bash gets one working folder per session (with its own TMPDIR), and
read_image opens deliberate crops at more than the 768 px frame budget.

In the Video-Index runs, bash shared one folder and /tmp across runs, so the agent
tripped over earlier sessions' files; and read_image shrank its crops to 768 px.
"""
import asyncio
import importlib
import os
import shutil
import tempfile
import unittest
from unittest import mock

from PIL import Image

bt = importlib.import_module("ambient.tools.bash_tool")
ri = importlib.import_module("ambient.tools.read_image")
vb = importlib.import_module("ambient.tools.video_backend")
disp = importlib.import_module("ambient.server.sandbox.dispatcher")


class BashWorkspace(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()
        self.p = [mock.patch.object(bt.settings, "bash_cwd", self.base),
                  mock.patch.object(bt.settings, "enable_bash_tool", True)]
        for p in self.p:
            p.start()

    def tearDown(self):
        for p in self.p:
            p.stop()
        shutil.rmtree(self.base, ignore_errors=True)

    def _run(self, scope, command):
        async def go():
            tok = vb.current_session_scope.set(scope)
            try:
                return await bt.bash(command)
            finally:
                vb.current_session_scope.reset(tok)
        return asyncio.run(go())[0]

    def test_each_session_has_its_own_folder_and_tmp(self):
        out_a = self._run(("ses_A", None), 'pwd; echo "$TMPDIR"; echo a > mine.txt')
        out_b = self._run(("ses_B", None), "pwd; ls")
        a = os.path.join(os.path.realpath(self.base), "sessions", "ses_A")
        self.assertIn(a, out_a)
        self.assertIn(os.path.join("sessions", "ses_A", "tmp") + "\n", out_a.split("stdout:")[1])
        self.assertIn(os.path.join("sessions", "ses_B"), out_b)
        self.assertNotIn("mine.txt", out_b)            # B can't see A's files

    def test_unsafe_session_ids_stay_inside_the_base(self):
        out = self._run(("../../etc", None), "pwd")
        self.assertIn(os.path.join(os.path.realpath(self.base), "sessions"), out)

    def test_outside_a_session_uses_the_shared_folder(self):
        out = self._run(None, "pwd")
        self.assertIn(os.path.realpath(self.base), out)
        self.assertNotIn("sessions", out)

    def test_session_video_is_linked_as_video_mp4(self):
        src = os.path.join(self.base, "source.mp4")
        with open(src, "wb") as fh:
            fh.write(b"\0")

        class Tools:
            def _local_source(self):
                return src

        with mock.patch.object(vb, "make_video_tools", lambda *_a, **_k: Tools()):
            out = self._run(("ses_V", "vid_1"), "readlink video.mp4")
        self.assertIn(src, out)


class DispatcherScope(unittest.TestCase):
    def test_tool_sees_its_session(self):
        seen = []

        async def probe(video_id: str):
            seen.append(vb.current_session_scope.get())
            return "ok", []

        d = disp.ToolDispatcher(video_id="vid_9")
        d.session_id = "ses_9"

        async def go():
            async for _ in d.call_tool("t1", "probe", {"video_id": "x"}):
                pass

        with mock.patch.dict("ambient.tools.TOOL_REGISTRY", {"probe": probe}):
            asyncio.run(go())
        self.assertEqual(seen, [("ses_9", "vid_9")])
        self.assertIsNone(vb.current_session_scope.get())   # reset after the call


class ReadImageSize(unittest.TestCase):
    def test_crops_keep_more_pixels_than_frames(self):
        d = tempfile.mkdtemp()
        try:
            p = os.path.join(d, "crop.png")
            Image.new("RGB", (2400, 1200), (10, 20, 30)).save(p)
            with mock.patch.object(ri.settings, "read_image_max_dim", 1536):
                self.assertEqual(ri._agent_max_dim(), 1536)
                url = ri._read_host_image(p, ri._agent_max_dim())
            import base64, io
            img = Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1])))
            self.assertEqual(img.size, (1536, 768))
            with mock.patch.object(ri.settings, "read_image_max_dim", 0), \
                    mock.patch.object(ri, "get_provider_quality_settings", lambda _m: None), \
                    mock.patch.object(ri.settings, "analysis_max_dim", 768):
                self.assertEqual(ri._agent_max_dim(), 768)
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
