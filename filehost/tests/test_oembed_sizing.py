######################################################################################################################
# ------------------------------------------------------------------------------------------------------------------ #
#                                 oembed.scaled_size - table driven tests (step 2)                                   #
# ------------------------------------------------------------------------------------------------------------------ #
######################################################################################################################
#
#
# The rules scaled_size(width, height, max_width, max_height) must follow:
#
#   1. A max of 0 means "no limit" on that axis.
#   2. Never upscale: an image that already fits inside the limits comes back unchanged.
#   3. Keep the aspect ratio: scale both sides by the same factor, so the tighter limit decides.
#   4. Round each side to the nearest whole pixel, and never return less than 1.
#   5. Raise ValueError for an image side that is 0 or negative, or a max that is negative.
#
# It is a pure function (numbers in, numbers out, no files and no database), so these are SimpleTestCases.

from django.test import SimpleTestCase

from filehost.oembed import scaled_size


class ScaledSizeTests(SimpleTestCase):

    # (image_width, image_height, max_width, max_height) -> (expected_width, expected_height)
    CASES = {
        # --- no limits ---
        "no limits":                          ((800, 600, 0, 0),        (800, 600)),
        "1x1 with no limits":                 ((1, 1, 0, 0),            (1, 1)),

        # --- both limits ---
        "both limits, exact 2x shrink":       ((800, 600, 400, 300),    (400, 300)),
        "both limits, width is tighter":      ((800, 600, 200, 200),    (200, 150)),
        "both limits, height is tighter":     ((600, 800, 300, 300),    (225, 300)),
        "both limits, 16:9 to 640x480 box":   ((1920, 1080, 640, 480),  (640, 360)),
        "image exactly fits the limits":      ((800, 600, 800, 600),    (800, 600)),

        # --- one limit ---
        "width limit only":                   ((800, 600, 400, 0),      (400, 300)),   # was 400x600 (stretched)
        "height limit only":                  ((800, 600, 0, 300),      (400, 300)),
        "16:9, height limit only":            ((1920, 1080, 0, 540),    (960, 540)),

        # --- limits looser on one axis ---
        "width limit tighter, height loose":  ((800, 600, 400, 700),    (400, 300)),   # was 400x700 (upscaled height)
        "height limit tighter, width loose":  ((800, 600, 1000, 300),   (400, 300)),

        # --- never upscale ---
        "limits larger than the image":       ((800, 600, 1000, 1000),  (800, 600)),
        "small image, large limits":          ((100, 100, 500, 500),    (100, 100)),   # was a crash
        "small image, one large limit":       ((100, 100, 500, 0),      (100, 100)),   # was 500x100

        # --- rounding ---
        "rounds to nearest, not down":        ((1000, 333, 300, 0),     (300, 100)),   # 333 * 0.3 = 99.9
        "extreme aspect ratio stays 1px":     ((10000, 10, 100, 0),     (100, 1)),     # 10 * 0.01 = 0.1
    }

    def test_table(self):
        for name, (arguments, expected) in self.CASES.items():
            with self.subTest(name):
                self.assertEqual(scaled_size(*arguments), expected)

    def test_returns_whole_numbers(self):
        for name, (arguments, _) in self.CASES.items():
            with self.subTest(name):
                width, height = scaled_size(*arguments)
                self.assertIsInstance(width, int)
                self.assertIsInstance(height, int)

    def test_invalid_input_raises_value_error(self):
        invalid = {
            "zero width":       (0, 100, 0, 0),
            "zero height":      (100, 0, 0, 0),
            "negative width":   (-1, 100, 0, 0),
            "negative height":  (100, -1, 0, 0),
            "negative max width":  (100, 100, -1, 0),
            "negative max height": (100, 100, 0, -1),
        }
        for name, arguments in invalid.items():
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    scaled_size(*arguments)

    def test_invariants_over_a_grid_of_inputs(self):
        """
        For lots of combinations the result must: never exceed a non-zero limit, never be bigger than the original,
        never be smaller than 1x1, and be unchanged if scaled again with the same limits.
        """
        sizes = (1, 2, 3, 7, 99, 100, 333, 640, 800, 1080, 1920, 10000)
        limits = (0, 1, 2, 50, 100, 300, 640, 1000)
        for width in sizes:
            for height in sizes:
                for max_width in limits:
                    for max_height in limits:
                        arguments = (width, height, max_width, max_height)
                        result_width, result_height = scaled_size(*arguments)
                        with self.subTest(arguments=arguments):
                            if max_width:
                                self.assertLessEqual(result_width, max_width)
                            if max_height:
                                self.assertLessEqual(result_height, max_height)
                            self.assertLessEqual(result_width, width)
                            self.assertLessEqual(result_height, height)
                            self.assertGreaterEqual(result_width, 1)
                            self.assertGreaterEqual(result_height, 1)
                            self.assertEqual(scaled_size(result_width, result_height, max_width, max_height),
                                             (result_width, result_height))