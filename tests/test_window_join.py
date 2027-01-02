"""How two overlapping windows' steps are joined (``stitch`` in segmenters/vlm.py).

The window answers are Tempora's own, around four joins of the wake egocentric sample
where the earlier join left a stretch to neither window or cut one action in two. Window
one is 0-120 s (or 300-420 s), window two starts 20 s before it ends.
"""
import unittest

from ambient.index.segmenters.vlm import stitch
from ambient.index.types import Segment


def segs(*rows):
    return [Segment(start=a, end=b, label=label) for a, b, label in rows]


def spans(out, lo, hi):
    return [(s.start, s.end, s.label) for s in out if s.end > lo and s.start < hi]


def holes(out, lo, hi):
    """Stretches of lo..hi that no step covers."""
    found, t = [], lo
    for s in sorted(out, key=lambda s: s.start):
        if s.start > t + 1e-6 and s.start < hi:
            found.append((t, s.start))
        t = max(t, s.end)
    return found + ([(t, hi)] if t < hi - 1e-6 else [])


class TestWindowJoin(unittest.TestCase):
    def test_ironing_is_not_left_to_neither_window(self):
        # Episode 39. Each window's ironing step has its middle on the other window's side,
        # which used to drop both: 106.5-113.2 s had no step though the iron is moving.
        a = segs((91.8, 98.8, "Iron the white towel"), (98.8, 104.7, "Fold the white towel"),
                 (104.7, 106.5, "Flatten the white towel"), (106.5, 115.6, "Iron the white towel"),
                 (115.6, 120.0, "Fold the white towel"))
        b = segs((100.0, 113.2, "Iron the white towel"), (113.2, 115.3, "Fold the white towel"),
                 (115.3, 126.3, "Iron the white towel"), (126.3, 130.7, "Pick up the white towel"))
        out = stitch([(0.0, 120.0), (100.0, 185.0)], [a, b])
        self.assertEqual(holes(out, 91.8, 130.7), [])
        # The cut is where both windows see a boundary (115.6 and 115.3), and the ironing
        # either side of it is one step.
        self.assertIn((106.5, 126.3, "Iron the white towel"), spans(out, 100, 130))

    def test_one_fold_is_not_cut_at_the_window_edge(self):
        # Episode 158. Window one's folding step ends at 420 s because its frames do, and
        # window two names the garment differently: one action became two steps.
        a = segs((375.1, 378.5, "Pick up the green dress from the bed"), (378.5, 420.0, "Fold the green dress"))
        b = segs((400.0, 430.3, "Fold the light green colored pants"),
                 (430.3, 434.0, "Place the light green colored pants in the suitcase"),
                 (434.0, 470.0, "Fold the brown colored pants"))
        out = stitch([(300.0, 420.0), (400.0, 490.3)], [a, b])
        self.assertEqual(spans(out, 375, 470), [
            (375.1, 378.5, "Pick up the green dress from the bed"),
            (378.5, 430.3, "Fold the green dress"),                              # one step, the earlier name
            (430.3, 434.0, "Place the green dress in the suitcase"),             # the same object, the same name
            (434.0, 470.0, "Fold the brown colored pants")])                     # other objects keep theirs

    def test_a_placing_step_survives_the_join(self):
        # Episode 7, 400-420 s: 406.4-410.9 s (the t-shirt going onto the table) had no step.
        a = segs((401.2, 404.4, "Place the light brown t-shirt on the display shelf"),
                 (404.4, 406.4, "Pick up the brown t-shirt"), (406.4, 414.4, "Place the brown t-shirt on the table"),
                 (414.4, 419.0, "Fold the brown t-shirt"))
        b = segs((401.6, 404.4, "Place the light brown t-shirt on the shelf"),
                 (404.4, 406.6, "Pick up the brown t-shirt from the carton"),
                 (406.6, 410.9, "Place the brown t-shirt on the table"), (410.9, 414.4, "Fold the brown t-shirt"),
                 (414.4, 419.3, "Fold the brown t-shirt"), (419.3, 425.3, "Fold the brown t-shirt"))
        out = stitch([(300.0, 420.0), (400.0, 521.2)], [a, b])
        self.assertEqual(holes(out, 401.2, 425.3), [])
        self.assertIn("Place the brown t-shirt on the table", [s.label for s in out if s.start < 408 < s.end])

    def test_each_side_keeps_its_own_labels_at_a_real_cut(self):
        # Episode 34: both windows see a boundary near 107 s. The steps either side keep
        # the labels their own window gave (one says blender, the other coffee machine;
        # only a step that runs through the join has its object renamed).
        a = segs((92.5, 99.0, "Scrub the blender with the sponge"), (99.0, 107.3, "Wipe the blender with the green kitchen rag"),
                 (107.3, 116.1, "Wipe the crevices of the blender with the green kitchen rag"))
        b = segs((104.5, 107.1, "Wipe the coffee machine with the green cloth"), (107.1, 108.1, "Transfer the green kitchen rag"),
                 (108.1, 116.2, "Wipe the coffee machine with the green kitchen rag"))
        out = stitch([(0.0, 120.0), (100.0, 220.0)], [a, b])
        self.assertEqual(spans(out, 92, 117), [
            (92.5, 99.0, "Scrub the blender with the sponge"),
            (99.0, 107.3, "Wipe the blender with the green kitchen rag"),
            (107.3, 108.1, "Transfer the green kitchen rag"),
            (108.1, 116.2, "Wipe the coffee machine with the green kitchen rag")])

    def test_one_window_alone_in_the_overlap(self):
        # Only the later window has a step there: it is kept whole.
        out = stitch([(0.0, 120.0), (100.0, 220.0)],
                     [segs((10.0, 90.0, "Walk to the sink")), segs((95.0, 130.0, "Wash the cup"), (130.0, 150.0, "Dry the cup"))])
        self.assertEqual([(s.start, s.end) for s in out], [(10.0, 90.0), (95.0, 130.0), (130.0, 150.0)])
        # An empty window changes nothing.
        self.assertEqual(len(stitch([(0.0, 120.0), (100.0, 220.0)], [segs((0.0, 120.0, "Walk")), []])), 1)
        self.assertEqual(len(stitch([(0.0, 120.0), (100.0, 220.0)], [[], segs((100.0, 220.0, "Walk"))])), 1)

    def test_captions_stay_with_their_steps(self):
        a = [Segment(0.0, 104.0, label="Pour the water", caption="Water goes in."),
             Segment(104.0, 120.0, label="Stir the tea", caption="A spoon stirs.")]
        b = [Segment(100.0, 104.2, label="Pour the water", caption="x"),
             Segment(104.2, 150.0, label="Stir the tea", caption="It is stirred.")]
        out = stitch([(0.0, 120.0), (100.0, 220.0)], [a, b])
        self.assertEqual([(s.start, s.end, s.caption) for s in out],
                         [(0.0, 104.2, "Water goes in."), (104.2, 150.0, "It is stirred.")])   # right of the cut is window two's


if __name__ == "__main__":
    unittest.main()
