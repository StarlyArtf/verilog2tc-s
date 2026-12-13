import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from verilog2tc.equivalence import verify_against_iverilog
from verilog2tc.tech_map import map_yosys_to_tc
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_route import route_and_emit
from verilog2tc.tc_wide import WideValue, materialize_range
from verilog2tc.yosys_frontend import detect_tool, run_yosys_to_json


def _yosys_available():
    try:
        detect_tool("yosys")
    except (FileNotFoundError, OSError):
        return False
    return True


def _iverilog_available():
    try:
        detect_tool("iverilog")
        detect_tool("vvp")
    except (FileNotFoundError, OSError):
        return False
    return True


class WideValueUnitTests(unittest.TestCase):
    def test_lazy_concat_and_demand_driven_cross_boundary_slices(self):
        graph = TCNetlist("wide", optimize=True)
        signals = [
            (graph.cc_input(64, f"part_{index}"), 64)
            for index in range(8)
        ]
        value = WideValue.from_signals(signals)
        self.assertEqual(value.width, 512)

        requests = [
            (0, 8),
            (61, 16),
            (125, 32),
            (253, 64),
            (384, 64),
        ]
        outputs = []
        for index, (start, width) in enumerate(requests):
            node = materialize_range(graph, value, start, width)
            outputs.append((f"slice_{index}", start, width))
            graph.cc_output(node, width, label=f"slice_{index}")
        graph.validate_physical_widths()

        values = {
            f"part_{index}": (
                0x9E3779B97F4A7C15 * (index + 1)
            ) & ((1 << 64) - 1)
            for index in range(8)
        }
        combined = sum(value << (64 * index) for index, value in enumerate(values.values()))
        result, _, _ = graph.step(values)
        for name, start, width in outputs:
            self.assertEqual(
                result[name],
                (combined >> start) & ((1 << width) - 1),
            )
        self.assertLessEqual(
            max(node["out_bits"] for node in graph.nodes), 64,
        )

    def test_physical_validation_rejects_wide_native_signal(self):
        graph = TCNetlist("invalid", optimize=False)
        source = graph.cc_input(64, "source")
        wide = graph._add("mux_word", 128, [source, source, source], out_bits=128)
        graph.cc_output(wide, 128, "wide")
        with self.assertRaisesRegex(ValueError, "Physical width violation"):
            graph.validate_physical_widths()


@unittest.skipUnless(_yosys_available(), "Yosys is not installed")
class WideVectorMappingTests(unittest.TestCase):
    def test_generated_alu_dynamic_index_fixture(self):
        design, top = run_yosys_to_json(
            ["tests/wide_vector_alu.v"], "ALU",
        )
        graph, _ = map_yosys_to_tc(design, top)
        self.assertEqual(graph.wide_report["maximum_logical_width"], 512)
        self.assertLessEqual(
            max(node["out_bits"] for node in graph.nodes), 64,
        )
        self.assertEqual(graph.wide_report["dynamic_word_select_count"], 1)
        self.assertEqual(graph.wide_report["mux_tree_depth"], 4)
        self.assertGreater(graph.wide_report["generated_mux_count"], 0)
        self.assertLessEqual(graph.wide_report["generated_mux_count"], 15)

        left = 0xFEDCBA98
        right = 0x12345678
        shift = right & 31
        signed_left = left - (1 << 32) if left & (1 << 31) else left
        signed_right = right - (1 << 32) if right & (1 << 31) else right
        expected = [
            (left + right) & 0xFFFFFFFF,
            (left - right) & 0xFFFFFFFF,
            left & right,
            left | right,
            left ^ right,
            int(signed_left < signed_right),
            int(left < right),
            ((left << shift) & 0xFFFFFFFF),
            left >> shift,
            (signed_left >> shift) & 0xFFFFFFFF,
            0, 0, 0, 0, 0, 0,
        ]
        for index, value in enumerate(expected):
            outputs, _, _ = graph.step({
                "clock": 0,
                "reset": 0,
                "io_types": index,
                "io_s1": left,
                "io_s2": right,
            })
            self.assertEqual(outputs["io_out"], value, msg=f"io_types={index}")

    def test_real_yosys_512_bit_dynamic_word_select(self):
        design, top = run_yosys_to_json(
            ["tests/wide_vector_cases.v"], "wide_dynamic_select",
        )
        shift_cells = [
            (name, cell) for name, cell in design["modules"][top]["cells"].items()
            if cell["type"] == "$shiftx"
        ]
        self.assertEqual(len(shift_cells), 1)
        cell_name, shift = shift_cells[0]
        self.assertEqual(len(shift["connections"]["A"]), 512)
        self.assertEqual(len(shift["connections"]["Y"]), 32)
        self.assertEqual(int(shift["parameters"]["B_SIGNED"], 2), 1)
        self.assertEqual(shift["connections"]["B"][:5], ["0"] * 5)

        graph, _ = map_yosys_to_tc(design, top)
        self.assertLessEqual(
            max(node["out_bits"] for node in graph.nodes),
            64,
        )
        muxes = [node for node in graph.nodes if node["kind"] == "mux_word"]
        self.assertEqual(len(muxes), 15)
        self.assertTrue(all(
            graph.provenance[node["id"]]["cell"] == cell_name for node in muxes
        ))
        self.assertEqual(graph.wide_report["dynamic_word_select_count"], 1)
        self.assertEqual(graph.wide_report["generated_mux_count"], 15)
        self.assertEqual(graph.wide_report["mux_tree_depth"], 4)

        values = {
            f"value_{index}": (0x9E3779B9 * index + 0x01234567) & 0xFFFFFFFF
            for index in range(16)
        }
        for index in range(16):
            outputs, _, _ = graph.step({"index": index, **values})
            self.assertEqual(outputs["result"], values[f"value_{index}"])

    @unittest.skipUnless(_iverilog_available(), "Icarus Verilog is not installed")
    def test_512_bit_dynamic_select_routes_reads_back_and_matches_iverilog(self):
        design, top = run_yosys_to_json(
            ["tests/wide_vector_cases.v"], "wide_dynamic_select",
        )
        graph, _ = map_yosys_to_tc(design, top)
        debug = {}
        blob, _ = route_and_emit(
            graph, layout="channels", verbose=False, debug=debug,
        )
        self.assertTrue(any(
            structure.kind == "mux_tree" and len(structure.nodes) == 15
            for structure in debug["recognition"].structures
        ))
        vectors = []
        for index in range(16):
            values = {
                f"value_{lane}": (
                    0xD1B54A32 * (lane + 1) + index * 0x55AA
                ) & 0xFFFFFFFF
                for lane in range(16)
            }
            vectors.append({"index": index, **values})
        with TemporaryDirectory() as scratch:
            circuit = Path(scratch) / "circuit.data"
            circuit.write_bytes(blob)
            result = verify_against_iverilog(
                ["tests/wide_vector_cases.v"],
                top,
                graph,
                str(circuit),
                set(),
                cycles=len(vectors),
                input_vectors=vectors,
            )
        self.assertEqual(result["cycles_verified"], 16)

    def test_non_power_of_two_and_padded_dynamic_word_selects(self):
        cases = [
            ("wide_dynamic_bits", 1, 4, 16, 0),
            ("wide_dynamic_words64", 64, 3, 8, 3),
            ("wide_dynamic_width24", 24, 3, 5, 3),
            ("wide_dynamic_three", 8, 2, 3, 2),
            ("wide_dynamic_five", 16, 3, 5, 3),
            ("wide_dynamic_ten", 8, 4, 10, 4),
            ("wide_dynamic_seventeen", 8, 5, 17, 5),
        ]
        for top, width, index_width, count, depth in cases:
            with self.subTest(top=top):
                design, resolved = run_yosys_to_json(
                    ["tests/wide_vector_cases.v"], top,
                )
                graph, _ = map_yosys_to_tc(design, resolved)
                self.assertLessEqual(
                    max(node["out_bits"] for node in graph.nodes), 64,
                )
                self.assertEqual(graph.wide_report["mux_tree_depth"], depth)
                self.assertEqual(graph.wide_report["dynamic_word_select_count"], 1)

                values = {
                    f"value_{index}": (
                        (0x01010101 * (index + 1)) ^ (index * 0x10203)
                    ) & ((1 << width) - 1)
                    for index in range(count)
                }
                for index in range(1 << index_width):
                    outputs, _, _ = graph.step({"index": index, **values})
                    expected = (
                        values[f"value_{index}"] if index < count else 0
                    )
                    self.assertEqual(outputs["result"], expected)

    def test_wide_concat_static_slices_cross_segment_boundaries(self):
        design, top = run_yosys_to_json(
            ["tests/wide_vector_cases.v"], "wide_static_slices",
        )
        graph, _ = map_yosys_to_tc(design, top)
        self.assertLessEqual(
            max(node["out_bits"] for node in graph.nodes), 64,
        )
        values = {
            f"value_{index}": (
                0x10203040 * (index + 1) + index * 0x55AA
            ) & 0xFFFFFFFF
            for index in range(16)
        }
        combined = sum(value << (32 * index) for index, value in enumerate(values.values()))
        slices = {
            "byte_cross_32": (29, 8),
            "half_cross_64": (61, 16),
            "word_cross_128": (125, 32),
            "qword_cross_256": (253, 64),
        }
        outputs, _, _ = graph.step(values)
        for name, (start, width) in slices.items():
            self.assertEqual(
                outputs[name],
                (combined >> start) & ((1 << width) - 1),
            )

    def test_wide_mux_pmux_and_bitwise_are_split_into_legal_chunks(self):
        def port(direction, bits):
            return {"direction": direction, "bits": bits}

        a0 = list(range(0, 64))
        a1 = list(range(64, 128))
        b0 = list(range(128, 192))
        b1 = list(range(192, 256))
        selector = [256, 257]
        y_mux = list(range(400, 528))
        y_pmux = list(range(600, 728))
        y_xor = list(range(800, 928))
        module = {
            "ports": {
                "a0": port("input", a0),
                "a1": port("input", a1),
                "b0": port("input", b0),
                "b1": port("input", b1),
                "s0": port("input", [selector[0]]),
                "s1": port("input", [selector[1]]),
                "mux_lo": port("output", y_mux[:64]),
                "mux_hi": port("output", y_mux[64:]),
                "pmux_lo": port("output", y_pmux[:64]),
                "pmux_hi": port("output", y_pmux[64:]),
                "xor_lo": port("output", y_xor[:64]),
                "xor_hi": port("output", y_xor[64:]),
            },
            "cells": {
                "mux": {
                    "type": "$mux",
                    "parameters": {
                        "A_WIDTH": "00000000000000000000000010000000",
                        "B_WIDTH": "00000000000000000000000010000000",
                        "Y_WIDTH": "00000000000000000000000010000000",
                        "S_WIDTH": "00000000000000000000000000000001",
                    },
                    "connections": {
                        "A": a0 + a1,
                        "B": b0 + b1,
                        "S": [selector[0]],
                        "Y": y_mux,
                    },
                },
                "pmux": {
                    "type": "$pmux",
                    "parameters": {
                        "WIDTH": "00000000000000000000000010000000",
                        "S_WIDTH": "00000000000000000000000000000010",
                    },
                    "connections": {
                        "A": a0 + a1,
                        "B": b0 + b1 + a1 + a0,
                        "S": selector,
                        "Y": y_pmux,
                    },
                },
                "xor": {
                    "type": "$xor",
                    "parameters": {
                        "A_WIDTH": "00000000000000000000000010000000",
                        "B_WIDTH": "00000000000000000000000010000000",
                        "Y_WIDTH": "00000000000000000000000010000000",
                    },
                    "connections": {
                        "A": a0 + a1,
                        "B": b0 + b1,
                        "Y": y_xor,
                    },
                },
            },
        }
        graph, _ = map_yosys_to_tc({"modules": {"top": module}}, "top")
        self.assertLessEqual(
            max(node["out_bits"] for node in graph.nodes), 64,
        )
        self.assertGreaterEqual(
            sum(node["kind"] == "mux_word" for node in graph.nodes), 4,
        )
        self.assertEqual(
            sum(node["kind"] == "xor_word" for node in graph.nodes), 2,
        )

        left = {**{
            "a0": 0x0123456789ABCDEF,
            "a1": 0xFEDCBA9876543210,
        }}
        right = {
            "b0": 0x8877665544332211,
            "b1": 0x99AABBCCDDEEFF00,
        }
        expected = right["b1"] << 64 | right["b0"]
        outputs_value, _, _ = graph.step({**left, **right, "s0": 1, "s1": 0})
        self.assertEqual(outputs_value["mux_lo"], expected & ((1 << 64) - 1))
        self.assertEqual(outputs_value["mux_hi"], expected >> 64)
        self.assertEqual(outputs_value["pmux_lo"], expected & ((1 << 64) - 1))
        self.assertEqual(outputs_value["pmux_hi"], expected >> 64)

        expected_xor = ((left["a1"] ^ right["b1"]) << 64 |
                        (left["a0"] ^ right["b0"]))
        self.assertEqual(outputs_value["xor_lo"], expected_xor & ((1 << 64) - 1))
        self.assertEqual(outputs_value["xor_hi"], expected_xor >> 64)

    def test_wide_mux_legalizes_128_256_and_512_bit_paths(self):
        ports = {}
        cells = {}
        next_bit = 0
        layouts = {}
        for width in (128, 256, 512):
            chunks = width // 64
            selectors = [next_bit]
            ports[f"s_{width}"] = {"direction": "input", "bits": selectors}
            next_bit += 1
            a_signals = []
            b_signals = []
            a_labels = []
            b_labels = []
            for label, target in (("a", a_signals), ("b", b_signals)):
                for index in range(chunks):
                    bits = list(range(next_bit, next_bit + 64))
                    next_bit += 64
                    name = f"{label}_{width}_{index}"
                    ports[name] = {"direction": "input", "bits": bits}
                    target.extend(bits)
                    if label == "a":
                        a_labels.append(name)
                    else:
                        b_labels.append(name)
            y_bits = list(range(next_bit, next_bit + width))
            next_bit += width
            for index in range(chunks):
                ports[f"y_{width}_{index}"] = {
                    "direction": "output",
                    "bits": y_bits[index * 64:(index + 1) * 64],
                }
            cells[f"mux_{width}"] = {
                "type": "$mux",
                "parameters": {
                    "A_WIDTH": format(width, "032b"),
                    "B_WIDTH": format(width, "032b"),
                    "Y_WIDTH": format(width, "032b"),
                    "S_WIDTH": format(1, "032b"),
                },
                "connections": {
                    "A": a_signals,
                    "B": b_signals,
                    "S": selectors,
                    "Y": y_bits,
                },
            }
            layouts[width] = (a_labels, b_labels)

        graph, _ = map_yosys_to_tc(
            {"modules": {"top": {"ports": ports, "cells": cells}}},
            "top",
        )
        self.assertLessEqual(max(node["out_bits"] for node in graph.nodes), 64)
        self.assertEqual(
            sum(node["kind"] == "mux_word" for node in graph.nodes), 14,
        )
        values = {}
        for width, (a_labels, b_labels) in layouts.items():
            for index, label in enumerate(a_labels):
                values[label] = (width.bit_length() * 0x1234567890ABCDEF +
                                 index * 0x1111111111111111) & ((1 << 64) - 1)
            for index, label in enumerate(b_labels):
                values[label] = (width + 0x0FEDCBA987654321 +
                                 index * 0x2222222222222222) & ((1 << 64) - 1)
            values[f"s_{width}"] = 1
        outputs, _, _ = graph.step(values)
        for width, (a_labels, b_labels) in layouts.items():
            for index in range(width // 64):
                self.assertEqual(outputs[f"y_{width}_{index}"], values[b_labels[index]])

    def test_non_aligned_dynamic_window_preserves_partial_out_of_range_bits(self):
        design, top = run_yosys_to_json(
            ["tests/wide_vector_cases.v"], "wide_dynamic_window",
        )
        graph, _ = map_yosys_to_tc(design, top)
        self.assertLessEqual(
            max(node["out_bits"] for node in graph.nodes), 64,
        )
        self.assertEqual(graph.wide_report["dynamic_window_select_count"], 1)
        self.assertEqual(graph.wide_report["mux_tree_depth"], 1)
        baseline, _ = map_yosys_to_tc(design, top, opt_level=0)
        self.assertEqual(baseline.wide_report["mux_tree_depth"], 7)
        self.assertLess(len(graph.nodes), len(baseline.nodes))
        self.assertEqual(graph.optimizer_report["rewrites"]["word_window"], 1)
        low = 0x0123456789ABCDEF
        high = 0xFEDCBA9876543210
        combined = high << 64 | low
        for offset in range(128):
            result, _, _ = graph.step({"offset": offset, "low": low, "high": high})
            self.assertEqual(result["result"], (combined >> offset) & 0xFFFFFFFF)

    def test_signed_negative_dynamic_window_uses_project_x_zero_policy(self):
        design, top = run_yosys_to_json(
            ["tests/wide_vector_cases.v"], "wide_dynamic_signed",
        )
        graph, _ = map_yosys_to_tc(design, top)
        self.assertEqual(graph.wide_report["dynamic_window_select_count"], 1)
        self.assertEqual(graph.wide_report["mux_tree_depth"], 3)
        low = 0xC001D00DFEEDFACE
        high = 0x123456789ABCDEF0
        combined = high << 64 | low
        for signed_offset in range(-4, 4):
            expected = 0
            for output_bit in range(32):
                source_bit = signed_offset + output_bit
                if 0 <= source_bit < 128:
                    expected |= ((combined >> source_bit) & 1) << output_bit
            result, _, _ = graph.step({
                "offset": signed_offset & 7,
                "low": low,
                "high": high,
            })
            self.assertEqual(
                result["result"], expected,
                msg=f"offset={signed_offset}, expected={expected:#x}, "
                    f"actual={result['result']:#x}",
            )

    def test_wide_reductions_and_comparisons_are_chunked(self):
        design, top = run_yosys_to_json(
            ["tests/wide_vector_cases.v"], "wide_reduce_compare",
        )
        graph, _ = map_yosys_to_tc(design, top)
        self.assertLessEqual(
            max(node["out_bits"] for node in graph.nodes), 64,
        )
        cases = [
            (0x0123456789ABCDEF, 0x1122334455667788,
             0x0123456789ABCDEF, 0x1122334455667788),
            (0xFFFFFFFFFFFFFFFF, 0xFFFFFFFFFFFFFFFF,
             0xFFFFFFFFFFFFFFFF, 0xFFFFFFFEFFFFFFFF),
            (0, 0, 0, 0),
            (0xAAAAAAAAAAAAAAAA, 0xAAAAAAAAAAAAAAAA, 1, 0),
        ]
        for left_low, left_high, right_low, right_high in cases:
            left = left_high << 64 | left_low
            right = right_high << 64 | right_low
            outputs, _, _ = graph.step({
                "left_low": left_low,
                "left_high": left_high,
                "right_low": right_low,
                "right_high": right_high,
            })
            self.assertEqual(outputs["equal"], int(left == right))
            self.assertEqual(outputs["less"], int(left < right))
            self.assertEqual(outputs["any_bit"], int(left != 0))
            self.assertEqual(outputs["all_bits"], int(left == (1 << 128) - 1))
            self.assertEqual(outputs["parity"], left.bit_count() & 1)

    def test_bmux_lowers_non_power_of_two_words_with_zero_padding(self):
        ports = {
            "index": {"direction": "input", "bits": [0, 1, 2]},
        }
        words = []
        for index in range(5):
            bits = list(range(100 + index * 16, 116 + index * 16))
            ports[f"value_{index}"] = {"direction": "input", "bits": bits}
            words.extend(bits)
        result_bits = list(range(300, 316))
        ports["result"] = {"direction": "output", "bits": result_bits}
        module = {
            "ports": ports,
            "cells": {
                "bmux": {
                    "type": "$bmux",
                    "parameters": {
                        "WIDTH": "00000000000000000000000000010000",
                        "S_WIDTH": "00000000000000000000000000000011",
                    },
                    "connections": {
                        "A": words + ["0"] * 48,
                        "S": [0, 1, 2],
                        "Y": result_bits,
                    },
                },
            },
        }
        graph, _ = map_yosys_to_tc({"modules": {"top": module}}, "top")
        self.assertEqual(graph.wide_report["dynamic_word_select_count"], 1)
        values = {f"value_{index}": 0x1200 + index for index in range(5)}
        for index in range(8):
            outputs, _, _ = graph.step({"index": index, **values})
            self.assertEqual(
                outputs["result"],
                values[f"value_{index}"] if index < 5 else 0,
            )


if __name__ == "__main__":
    unittest.main()
