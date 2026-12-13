import unittest

from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_primitives import TARGET


class TargetCapabilitiesTests(unittest.TestCase):
    def test_width_boundaries_use_real_port_roles(self):
        for width in (1, 7, 8, 15, 16, 24, 31, 32, 63, 64, 65,
                      96, 127, 128, 129, 255, 256, 512):
            with self.subTest(width=width):
                self.assertEqual(TARGET.supports_custom_port(width), width <= 64)
                self.assertEqual(TARGET.supports_concat(1, width), width < 64)
        self.assertTrue(TARGET.supports_operation("less_u", (64, 64), 1))
        self.assertFalse(TARGET.supports_operation("less_u", (64, 64), 64))
        self.assertFalse(TARGET.supports_operation("mux_word", (8, 8, 8), 8))
        self.assertFalse(TARGET.supports_operation("sub", (32, 32), 32))
        self.assertTrue(TARGET.supports_slice(64, 63, 1))
        self.assertFalse(TARGET.supports_slice(64, 63, 2))

    def test_physical_validation_rejects_miswired_mux_selector(self):
        graph = TCNetlist()
        data = graph.cc_input(8, "data")
        graph.cc_output(graph.mux(data, data, data), 8, "y")
        with self.assertRaisesRegex(ValueError, "Physical width violation"):
            graph.validate_physical_widths()
