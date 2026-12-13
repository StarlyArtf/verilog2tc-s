import unittest

from verilog2tc.tc_geometry import footprint


class ConstantGeometryTests(unittest.TestCase):
    def test_on_off_body_is_one_anchor_cell_and_output_is_adjacent(self):
        # Original v16 saves place the wire at anchor+(1,0). The game sprite
        # is centered on the anchor cell, so the logical keepout is 1x1.
        for kind in ("on", "off"):
            with self.subTest(kind=kind):
                shape = footprint(kind, (10, -1), 0)
                self.assertEqual(shape.body, frozenset({(10, -1)}))
                self.assertEqual(shape.inputs, ())
                self.assertEqual(shape.output, (11, -1))
                self.assertNotIn(shape.output, shape.body)

    def test_on_off_rotates_around_its_single_body_cell(self):
        expected = {
            0: (1, 0),
            1: (0, 1),
            2: (-1, 0),
            3: (0, -1),
        }
        for rotation, delta in expected.items():
            with self.subTest(rotation=rotation):
                shape = footprint("on", (4, 7), rotation)
                self.assertEqual(shape.body, frozenset({(4, 7)}))
                self.assertEqual(shape.output, (4 + delta[0], 7 + delta[1]))


if __name__ == "__main__":
    unittest.main()
