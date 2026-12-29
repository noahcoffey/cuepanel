"""Tests for the pretend equipment in demo.py."""
import time
import unittest

import demo
import server

ASK_PAN_TILT = bytes([0x81, 9, 6, 0x12, 0xFF])


class HeadTest(unittest.TestCase):
    def setUp(self):
        self.now = 0.0

    def head(self, position):
        return demo.DemoHead(position, clock=lambda: self.now)

    def test_preset_takes_time_and_position_is_true(self):
        h = self.head("true")
        start = h.visca(ASK_PAN_TILT)
        h.recall(1)
        self.now = 0.5
        middle = h.visca(ASK_PAN_TILT)
        self.now = 10
        end = h.visca(ASK_PAN_TILT)
        self.assertEqual(len({start, middle, end}), 3)
        self.assertEqual(h.position(), h.PRESETS[1])

    def test_position_can_jump_to_the_target(self):
        h = self.head("target")
        h.recall(1)
        early = h.visca(ASK_PAN_TILT)
        self.assertNotEqual(h.position(), h.PRESETS[1])
        self.now = 10
        self.assertEqual(h.visca(ASK_PAN_TILT), early)

    def test_moves_go_the_right_way_and_stop(self):
        h = self.head("true")
        for p in server.move_commands(server.STILL, (1, 1, 1), 5):
            h.visca(p)
        self.now = 0.5
        self.assertTrue(all(v > 0 for v in h.position()))
        for p in server.move_commands((1, 1, 1), server.STILL, 5):
            h.visca(p)
        stopped = h.position()
        self.now = 5
        self.assertEqual(h.position(), stopped)

    def test_unknown_preset_is_rejected(self):
        with self.assertRaises(OSError):
            self.head("true").recall(99)

    def test_goes_back_to_a_reported_position(self):
        cam = demo.DemoCamera({"id": "x"})
        cam.head.at = cam.head.PRESETS[1]
        before = cam._read_position()
        cam.head.at = cam.head.PRESETS[3]
        cam._travel({"preset": None, "position": before})
        time.sleep(0.01)
        cam.head.clock = lambda t=time.monotonic() + 20: t
        self.assertTrue(server.near(cam._read_position(), before))


class PhotoTest(unittest.TestCase):
    def test_views_are_distinct_and_repeatable(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Photo previews need Pillow")
        import io
        views = demo.FIXED_VIEWS + [
            ("stage", pose) for presets in demo.PRESETS.values() for pose in presets.values()]
        frames = set()
        for name, pose in views:
            for value, (low, high) in zip(pose, demo.DemoHead.LIMITS):
                self.assertTrue(low <= value <= high)
            jpeg = demo.draw(name, pose)
            with Image.open(io.BytesIO(jpeg)) as image:
                self.assertEqual(image.size, (640, 360))
                image.verify()
            self.assertEqual(jpeg, demo.draw(name, pose))
            frames.add(jpeg)
        self.assertEqual(len(frames), len(views))


class WirecastTest(unittest.TestCase):
    def changed(self, go_takes):
        w = demo.DemoWirecast(go_takes)
        before = list(w.live)
        w.select(2, 202)
        w.select(3, 305)
        self.assertEqual(w.live, before)
        w.go(3)
        return [i + 1 for i in range(5) if w.live[i] != before[i]]

    def test_go_takes_one_or_all(self):
        self.assertEqual(self.changed("one"), [3])
        self.assertEqual(self.changed("all"), [2, 3])


if __name__ == "__main__":
    unittest.main()
