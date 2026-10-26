import json
import unittest

from bvd.progress import ProgressTracker

PARTS = ('BVD-PARTS "133+140" [{"format_id": "133", "filesize": 433081, "filesize_approx": 433080}, '
         '{"format_id": "140", "filesize": 309288, "filesize_approx": 309287}]')


def prog(fid, **p):
    return f"BVD-PROGRESS {json.dumps(fid)} {json.dumps(p)}"


class ProgressTrackerTest(unittest.TestCase):
    def test_unrelated_lines(self):
        t = ProgressTracker()
        self.assertIsNone(t.feed("[youtube] Extracting URL"))
        self.assertIsNone(t.feed("BVD-PROGRESS not json"))

    def test_progress_before_parts_ignored(self):
        self.assertIsNone(ProgressTracker().feed(prog("133", status="downloading", downloaded_bytes=1, total_bytes=2)))

    def test_two_parts_weighted_by_size(self):
        t = ProgressTracker()
        t.feed(PARTS)
        self.assertEqual(
            t.feed(prog("133", status="downloading", downloaded_bytes=216540, total_bytes=433081, speed=2000000.0, eta=3)),
            {"event": "progress", "percent": 29.2, "speed": 2000000.0, "eta": 3})
        self.assertEqual(
            t.feed(prog("133", status="finished", downloaded_bytes=433081, total_bytes=433081))["percent"], 58.3)
        self.assertEqual(
            t.feed(prog("140", status="downloading", downloaded_bytes=154644, total_bytes=309288))["percent"], 79.2)
        self.assertEqual(
            t.feed(prog("140", status="finished", downloaded_bytes=309288, total_bytes=309288)), {"event": "merging"})
        self.assertEqual(t.feed('BVD-DONE "/home/fran/Descargas/Me at the zoo.mp4"'),
                         {"event": "done", "path": "/home/fran/Descargas/Me at the zoo.mp4"})

    def test_single_part_ignores_foreign_ids(self):
        t = ProgressTracker()
        t.feed('BVD-PARTS "133" []')
        self.assertEqual(
            t.feed(prog("133", status="downloading", downloaded_bytes=1024, total_bytes=433081))["percent"], 0.2)
        self.assertIsNone(t.feed(prog(None, status="finished", downloaded_bytes=10, total_bytes=10)))

    def test_fragments_when_no_totals(self):
        t = ProgressTracker()
        t.feed('BVD-PARTS "hls-1080p" []')
        self.assertEqual(t.feed(prog("hls-1080p", status="downloading", downloaded_bytes=5000000,
                                     fragment_index=30, fragment_count=120))["percent"], 25.0)

    def test_equal_weights_when_a_size_is_unknown(self):
        t = ProgressTracker()
        t.feed('BVD-PARTS "a+b" [{"format_id": "a", "filesize": null, "filesize_approx": null}, '
               '{"format_id": "b", "filesize": 100, "filesize_approx": 100}]')
        self.assertEqual(t.feed(prog("a", status="downloading", downloaded_bytes=50, total_bytes=100))["percent"], 25.0)

    def test_never_goes_backwards(self):
        t = ProgressTracker()
        t.feed('BVD-PARTS "x" []')
        t.feed(prog("x", status="downloading", downloaded_bytes=50, total_bytes_estimate=100))
        self.assertEqual(
            t.feed(prog("x", status="downloading", downloaded_bytes=50, total_bytes_estimate=200))["percent"], 50.0)


if __name__ == "__main__":
    unittest.main()
