"""Kitty graphics placement: viewport cropping and the source-rectangle crop math.

Images are floating overlays, so the TUI must clip each one to the transcript viewport:
an image running past the bottom is cut there (it would otherwise overlap the input box),
one anchored above the top shows its remaining slice (it would otherwise vanish), and a
fully off-screen image is not placed at all. The crop uses the kitty source-rectangle keys
y/h (pixels) plus r (display rows); these tests pin that math and the row mapping.
"""

import unittest

from tau.tui.app import _kitty_place, _viewport_image_placements

ESC = "\x1b_G"


def controls(escape: str) -> dict:
    """Parse a `ESC_G k=v,... ESC\\` placement escape's control keys into a dict."""
    assert escape.startswith(ESC) and escape.endswith("\x1b\\"), f"not a placement escape: {escape!r}"
    body = escape[len(ESC):-2]
    if body.endswith(";"):  # placements carry no payload, but tolerate the separator
        body = body[:-1]
    out = {}
    for pair in body.split(","):
        key, _, value = pair.partition("=")
        out[key] = value
    return out


class KittyPlaceTest(unittest.TestCase):
    def test_fully_visible_image_has_no_crop(self):
        c = controls(_kitty_place(1, 10, 10, 0, 10, 100))
        self.assertEqual(c["a"], "p")
        self.assertEqual(c["i"], "1")
        self.assertEqual(c["c"], "10")
        self.assertEqual(c["r"], "10")
        self.assertEqual(c["C"], "1")
        self.assertNotIn("y", c)
        self.assertNotIn("h", c)

    def test_bottom_crop_shrinks_display_rows_and_source_height(self):
        # 10-row, 100px image; only the top 4 rows are in the viewport.
        c = controls(_kitty_place(1, 10, 10, 0, 4, 100))
        self.assertEqual(c["r"], "4")
        self.assertEqual(c["y"], "0")
        self.assertEqual(c["h"], "40")  # top 40% of the pixels

    def test_top_crop_offsets_the_source_and_shrinks_rows(self):
        # 10-row, 100px image; the top 3 rows are scrolled above the viewport.
        c = controls(_kitty_place(1, 10, 10, 3, 7, 100))
        self.assertEqual(c["r"], "7")
        self.assertEqual(c["y"], "30")  # skip the first 30% of the pixels
        self.assertEqual(c["h"], "70")

    def test_unknown_pixel_height_falls_back_to_plain_placement(self):
        # Without a pixel height the source rectangle cannot be computed; place the
        # whole image rather than emit a bogus crop.
        c = controls(_kitty_place(1, 10, 10, 3, 7, 0))
        self.assertNotIn("y", c)
        self.assertNotIn("h", c)
        self.assertEqual(c["r"], "7")

    def test_crop_height_is_at_least_one_pixel(self):
        # A 1-row crop of a 3px-tall image still asks for a whole pixel of source.
        c = controls(_kitty_place(1, 10, 3, 0, 1, 3))
        self.assertEqual(int(c["h"]), 1)


class ViewportMappingTest(unittest.TestCase):
    def map(self, placements, start, transcript_height, n_startup=0):
        return _viewport_image_placements(placements, start, n_startup, transcript_height)

    def test_fully_visible_image_maps_to_its_anchor_row(self):
        result = self.map({2: [(1, 10, 5)]}, start=0, transcript_height=10)
        self.assertEqual(result, {2: [(1, 10, 5, 0, 5)]})

    def test_image_anchored_above_the_top_is_cropped_not_dropped(self):
        # Image spans transcript rows [0,5); the viewport starts at row 2, so rows
        # [2,5) are visible: 2 hidden above, 3 shown, placed at frame row 0.
        result = self.map({0: [(1, 10, 5)]}, start=2, transcript_height=10)
        self.assertEqual(result, {0: [(1, 10, 5, 2, 3)]})

    def test_image_running_past_the_bottom_is_cut(self):
        # Image spans [6,11) but the viewport ends at row 10: 4 visible, 0 hidden.
        result = self.map({6: [(1, 10, 5)]}, start=0, transcript_height=10)
        self.assertEqual(result, {6: [(1, 10, 5, 0, 4)]})

    def test_image_fully_above_the_viewport_is_dropped(self):
        self.assertEqual(self.map({0: [(1, 10, 3)]}, start=5, transcript_height=10), {})

    def test_image_fully_below_the_viewport_is_dropped(self):
        self.assertEqual(self.map({20: [(1, 10, 3)]}, start=0, transcript_height=10), {})

    def test_image_taller_than_the_viewport_is_clipped_both_ends(self):
        # 20-row image anchored at -5 over a 10-row viewport: 5 hidden above, 10 shown.
        result = self.map({0: [(1, 10, 20)]}, start=5, transcript_height=10)
        self.assertEqual(result, {0: [(1, 10, 20, 5, 10)]})

    def test_startup_lines_offset_the_anchor_row(self):
        # Three startup lines push transcript row 0 to frame row 3 when pinned to top.
        result = self.map({0: [(1, 10, 5)]}, start=0, transcript_height=10, n_startup=3)
        self.assertEqual(result, {3: [(1, 10, 5, 0, 5)]})

    def test_multiple_images_can_share_a_frame_row(self):
        result = self.map({0: [(1, 10, 5), (2, 8, 3)]}, start=0, transcript_height=10)
        self.assertEqual(result[0], [(1, 10, 5, 0, 5), (2, 8, 3, 0, 3)])


if __name__ == "__main__":
    unittest.main()