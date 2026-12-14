"""Structural inference, game reset semantics and serialized SRAM ports."""
import random
import unittest

from verilog2tc.tc_binary import parse_circuit_bytes
from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_optimizer import TCOptimizer
from verilog2tc.tc_provenance import validate_provenance
from verilog2tc.tc_route import route_and_emit
from verilog2tc.tc_validation import extract_netlist, validate_layout
from verilog2tc.tech_map import map_yosys_to_tc
from verilog2tc.yosys_frontend import run_yosys_to_json


def bank(width=8, ports=2, zero=False, reset=None, fault=None):
    g = TCNetlist(optimize=True)
    wa = g.cc_input(3, "wa")
    en = g.cc_input(1, "en")
    data = g.cc_input(width, "data")
    if reset is not None:
        rst = g.cc_input(1, "rst")
        data = g.mux(rst, data, g.const(reset, width), width)
    words = [g.const(0, width)] if zero else []
    for j in range(len(words), 8):
        enable = g.and1(en, g.eq(wa, g.const(j, 3), 3))
        if reset is not None:
            enable = g.or1(rst, enable)
        payload = g.notw(data, width) if j == 4 and fault == "write" else data
        words.append(g.register(width, enable, payload))
    if fault == "tap":
        g.cc_output(words[3], width, "tap")
    if fault == "order":
        words[1], words[2] = words[2], words[1]
    for port in range(ports):
        addr = g.cc_input(3, f"r{port}")
        level = words
        for bit in range(3):
            sel = g.slice(addr, bit, 1)
            level = [g.mux(sel, x, y, width) for x, y in zip(level[::2], level[1::2])]
        g.cc_output(level[0], width, f"y{port}")
    return g


class RegisterFileTests(unittest.TestCase):
    def test_same_cycle_read_and_multiple_ports(self):
        rng = random.Random(314)
        for width, ports in ((8, 1), (16, 2), (32, 3), (64, 2)):
            g = bank(width, ports)
            opt = TCOptimizer().run(g)
            opt.validate_physical_widths()
            info, = opt.optimizer_report["register_files"]
            self.assertEqual((info["bytes"], info["reads"]), (width, ports))
            self.assertFalse(info["reset_clear_removed"])
            old, new = {}, {}
            for j in range(96):
                vec = dict(wa=j%8, en=int(j%3 != 0), data=rng.getrandbits(width))
                vec.update({f"r{k}": (j+k)%8 for k in range(ports)})
                expected, old, _ = g.step(vec, old)
                actual, new, _ = opt.step(vec, new)
                self.assertEqual(actual, expected)

    def test_game_reset_and_zero_register_on_readback(self):
        for ports in (1, 2):
            with self.assertWarnsRegex(UserWarning, "retains register contents"):
                g = TCOptimizer().run(bank(16, ports, zero=True, reset=0))
            blob, _ = route_and_emit(g, verbose=False)
            board = parse_circuit_bytes(blob)
            ram, = [n for n in board["components"] if n["kind"] == "ram"]
            self.assertEqual((ram["buffer_size"], ram["init_data"]), (16, "zeroes"))
            model = extract_netlist(board, validate_layout(g, board))
            state = {}
            for rst, addr, data, expected in ((0, 3, 456, 0), (1, 3, 9, 456),
                                              (0, 0, 11, 456), (0, 3, 1, 456)):
                vec = dict(wa=addr, data=data, en=1, rst=rst, r0=3)
                if ports == 2:
                    vec["r1"] = 0
                got, state, _ = model.step(vec, state)
                self.assertEqual(got["y0"], expected)
                if ports == 2:
                    self.assertEqual(got["y1"], 0)

    def test_do_not_drop_observable_state_or_nonzero_reset(self):
        for g in [bank(fault=f) for f in ("write", "tap", "order")] + [bank(reset=5)]:
            opt = TCOptimizer().run(g)
            self.assertFalse(opt.optimizer_report["register_files"])
            self.assertEqual(sum(n["kind"] == "register_word" for n in opt.nodes), 8)

    def test_real_rv32i_register_file(self):
        design = run_yosys_to_json(["examples/rv32i.v"], "rv32i", verbose=False)
        with self.assertWarnsRegex(UserWarning, "32x32"):
            g, _ = map_yosys_to_tc(*design)
        self.assertFalse(validate_provenance(g))
        ram, = [n for n in g.nodes if n["kind"] == "sram_bank"]
        self.assertEqual(ram["settings"], [128, 2, 1])
        self.assertEqual(sum(n["kind"] == "register_word" for n in g.nodes), 2)
        self.assertTrue(g.optimizer_report["register_files"][0]["zero_register"])
        # addi x1,x0,42 ; warm reset ; sw x1,0(x0)
        state = {}
        for rst, insn in [(1, 0), (0, 0x02a00093), (1, 0x00100093), (0, 0x00102023)]:
            got, state, _ = g.step_logical(dict(rst=rst, imem_rdata=insn, dmem_rdata=0), state)
        self.assertEqual((got["dmem_wstrb"], got["dmem_wdata"]), (15, 42))
