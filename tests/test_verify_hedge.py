"""One verification turn before an agent answer is accepted
(settings.verify_final_answers: off | hedged | always)."""
import unittest
from types import SimpleNamespace
from unittest import mock

from ambient.server import runner as r


class HedgeDetection(unittest.TestCase):
    def test_flags_doubt_seen_in_benchmark_answers(self):
        for text in [
            "I chose D, but the frames don't clearly show it, so treat this answer as uncertain.",
            "I'm choosing D, though I didn't check this with the tools.",
            "No option fits the video well, and A is the closest match.",
            "I counted 3, though I'm not fully certain.",
            "I picked 45° over 90° by judgement.",
            "I estimate about 13 seconds.",
            "My estimate is roughly 11–13 seconds, so this is approximate.",
            "The exact angles are my estimates from the frames, not measurements.",
            "The hand isn't clearly aimed at the hat in every frame.",
        ]:
            with self.subTest(text=text):
                self.assertIsNotNone(r._HEDGE_RE.search(text))

    def test_leaves_confident_answers_alone(self):
        for text in [
            "The man moves the chair at about 13.5-16 s while the camera pans right.",
            '{"answer_letter": "B", "reason": "The cut starts at 171 s and ends at 180 s."}',
            "Approximately 15 seconds, measured from 284 s to 299 s.",
        ]:
            with self.subTest(text=text):
                self.assertIsNone(r._HEDGE_RE.search(text))


class VerificationGate(unittest.TestCase):
    def _runner(self, **kw):
        s = SimpleNamespace(**{"max_turns_per_run": 120, "max_tool_calls_per_run": 60,
                               "_run_tool_call_count": 0, "_verify_asked": False, **kw})
        s._run_budget_exhausted = lambda: None
        return s

    def _nudge(self, s, text, turn=1):
        return r.SessionRunner._verification_nudge(s, text, turn)

    def test_hedged_mode_asks_only_for_doubtful_answers(self):
        with mock.patch.object(r.settings, "verify_final_answers", "hedged"):
            msg, hedge = self._nudge(self._runner(), "Treat this answer as uncertain.")
            self.assertEqual(hedge, "uncertain")
            self.assertIn('"uncertain"', msg)
            self.assertIsNone(self._nudge(self._runner(), "The cut ends at 180 s."))

    def test_always_mode_asks_every_answer_once(self):
        with mock.patch.object(r.settings, "verify_final_answers", "always"):
            s = self._runner()
            msg, hedge = self._nudge(s, "The cut ends at 180 s.")
            self.assertIsNone(hedge)
            self.assertEqual(msg, r._CHECK_NUDGE)
            # Timing and counting answers get checked at their boundaries and gaps.
            self.assertIn("every gap or pause", msg)
            self.assertIn("grab_frames", msg)
            self.assertIn("runs until X is finished", msg)
            s._verify_asked = True
            self.assertIsNone(self._nudge(s, "The cut ends at 180 s.", 2))
            # No budget left to act on it: accept the answer as it is.
            self.assertIsNone(self._nudge(self._runner(_run_tool_call_count=59), "x"))
            self.assertIsNone(self._nudge(self._runner(), "x", turn=119))
            self.assertIsNone(self._nudge(self._runner(), "   "))

    def test_off_by_default(self):
        with mock.patch.object(r.settings, "verify_final_answers", "off"):
            self.assertIsNone(self._nudge(self._runner(), "Treat this answer as uncertain."))


if __name__ == "__main__":
    unittest.main()
