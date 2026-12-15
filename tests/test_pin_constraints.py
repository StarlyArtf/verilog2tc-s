import unittest

from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_pin_map import pin_map, validate_pins, verify_slots
from verilog2tc.tc_route import route_and_emit, RoutingFailure


def pin(slot, mode, side=None, direction="input", **options):
    spec = dict(direction=direction, bits=1, mode=mode, **options)
    if side:
        spec["side"] = side
    if slot is not None:
        spec["slot"] = slot
    return spec


class PinConstraintTests(unittest.TestCase):
    def graph(self):
        g = TCNetlist("mixed")
        a, b = [g.cc_input(1, name) for name in "ab"]
        g.cc_output(g.and1(a, b), 1, "y")
        return g

    def test_physical_sides_across_backends(self):
        pins = {"a": pin([0, -4], "vertical", "top"),
                "b": pin([4, 0], "horizontal", "right"),
                "y": pin([0, 4], "edge", "bottom", "output")}
        for mode in ("auto", "maze", "pcl", "pcl-ex", "channels", "topology"):
            with self.subTest(layout=mode):
                blob, stats = route_and_emit(self.graph(), layout=mode, locked_pins=pins,
                                             fallback="strict", verbose=False)
                self.assertEqual(stats["canvas"]["pin_movement"]["count"], 0)
                for name, ray in zip("aby", ("up", "right", "down")):
                    self.assertIn(ray, stats["canvas"]["pin_access"][name])
                    self.assertEqual(pin_map(blob)[name]["slot"], pins[name]["slot"])

    def test_auto_without_slot_and_readback_side(self):
        pins = {"a": pin(None, "auto", "top"), "b": pin(None, "auto", "bottom"),
                "y": pin(None, "auto", "left", "output")}
        blob, stats = route_and_emit(self.graph(), layout="channels", locked_pins=pins, verbose=False)
        canvas = stats["canvas"]
        self.assertEqual(pin_map(blob), canvas["auto_pins"])
        canvas["pin_access"]["a"] = ["left"]
        with self.assertRaisesRegex(ValueError, "blocked top"):
            verify_slots(blob, pins, canvas)

    def blocked(self, mode="horizontal", side="left", limit=2):
        g = TCNetlist("blocked")
        a, b, c = [g.cc_input(1, name) for name in ("data", "en", "other")]
        pins = {"data": pin([0, 0], mode, side, max_move=limit, group="bus"),
                "en": pin([0, 5], mode, side, group="bus"),
                "other": pin([-4, 6], "horizontal", "left", group="other")}
        for name, src, slot in zip("wxyz", (a, b, a, c), ([-1, 0], [3, 0], [0, -3], [0, 3])):
            g.cc_output(src, 1, name)
            pins[name] = pin(slot, "fixed", direction="output")
        return g, pins

    def test_rigid_group_does_not_drag_other_inputs(self):
        g, pins = self.blocked()
        blob, stats = route_and_emit(g, layout="pcl", locked_pins=pins, verbose=False)
        deltas = stats["canvas"]["pin_deltas"]
        self.assertEqual(deltas["data"], [-2, 0])
        self.assertEqual(deltas["en"], deltas["data"])
        self.assertEqual(deltas["other"], [0, 0])
        self.assertEqual(pin_map(blob)["data"]["slot"], [-2, 0])
        deltas["en"] = [0, 0]
        with self.assertRaisesRegex(ValueError, "group translation"):
            verify_slots(blob, pins, stats["canvas"])

    def test_group_limit_never_allows_blocked_export(self):
        g, pins = self.blocked(limit=1)
        with self.assertRaisesRegex(RoutingFailure, "max_move"):
            route_and_emit(g, layout="pcl", locked_pins=pins, verbose=False)

    def test_two_dimensional_escape(self):
        g, pins = self.blocked("flexible", None, 1)
        blob, stats = route_and_emit(g, layout="pcl", locked_pins=pins, verbose=False)
        self.assertEqual(stats["canvas"]["pin_movement"]["maximum"], 1)
        self.assertNotEqual(pin_map(blob)["data"]["slot"][1], 0)
        self.assertTrue(stats["canvas"]["pin_access"]["data"])

    def test_fixed_blocked_rejected_even_with_auto(self):
        g, pins = self.blocked()
        pins["data"] = pin([0, 0], "fixed")
        pins["en"] = pin(None, "auto", "bottom")
        with self.assertRaisesRegex(ValueError, "blocked on all four sides"):
            route_and_emit(g, layout="pcl", locked_pins=pins, verbose=False)

    def test_edge_slides_and_vertical_moves_outward(self):
        for mode in ("edge", "vertical", "auto"):
            with self.subTest(mode=mode):
                g = TCNetlist("top")
                a = g.cc_input(1, "a")
                pins = {"a": pin(None if mode == "auto" else [0, -2], mode, "top")}
                for name, slot in zip("xy", ([0, -3], [4, 0])):
                    g.cc_output(a, 1, name)
                    pins[name] = pin(slot, "fixed", direction="output")
                blob, stats = route_and_emit(g, layout="pcl", locked_pins=pins, verbose=False)
                x, y = pin_map(blob)["a"]["slot"]
                self.assertIn("up", stats["canvas"]["pin_access"]["a"])
                if mode == "edge":
                    self.assertEqual((abs(x), y), (1, -2))
                elif mode == "vertical":
                    self.assertEqual((x, y), (0, -4))
                else:
                    self.assertNotEqual(x, 0)

    def test_auto_cannot_block_last_ray(self):
        g = TCNetlist("last_ray")
        a = g.cc_input(1, "a")
        pins = {"a": pin(None, "auto", "left")}
        for name, slot in zip("wxyz", ([0, 0], [3, 0], [0, -3], [0, 3])):
            g.cc_output(a, 1, name)
            pins[name] = pin(slot, "fixed", direction="output")
        blob, stats = route_and_emit(g, layout="pcl", locked_pins=pins, verbose=False)
        self.assertEqual(stats["canvas"]["pin_access"]["w"], ["left"])
        self.assertNotEqual(pin_map(blob)["a"]["slot"][1], 0)

    def test_designated_face_must_be_free_even_if_other_rays_are_open(self):
        pins = {"a": pin([-3, 0], "fixed", "left"),
                "b": pin([-4, 0], "fixed"),
                "y": pin([4, 0], "fixed", direction="output")}
        with self.assertRaisesRegex(ValueError, "blocked left"):
            validate_pins(pins, self.graph())

    def test_incompatible_constraints(self):
        for spec in (pin([0, 1], "edge"), pin([0, 1], "horizontal", "top"),
                     pin([0, 1], "vertical", "left"), pin([0, 1], "flexible", max_move=-1),
                     pin([0, 1], "flexible", max_move=True), pin([0, 1], "fixed", group=""),
                     pin(None, "auto", group="bus"), pin(None, "fixed")):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                validate_pins({"a": spec})
        with self.assertRaisesRegex(ValueError, "share mode"):
            validate_pins({"a": pin([0, 1], "vertical", "top", group="bus"),
                           "b": pin([1, 0], "horizontal", "left", group="bus")})
