from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

from verilog2tc.cli import main
from verilog2tc.sim_compare import hook_run, report


class SimulationCompareTests(unittest.TestCase):
    def test_log_selects_only_starred_fields_in_one_run(self):
        with TemporaryDirectory() as d:
            log = Path(d) / "hook.log"
            log.write_text(
                "12:00:00-007-fdp mode=field cand=*8-8-3744\n"
                "12:00:01-017-lcmr2 sunk=40 skipped_cheap=56\n"
                "12:00:01-017-fdp mode=field cand=*43-43-41065,4-5-4088-valid;*3-4-60\n"
                "12:00:01-017-lazy stage=exec bytes=109460\n"
                "12:00:01-018-lazy wait=reset\n")
            result = hook_run(log, 17)
            self.assertEqual(result["lazy"]["bytes"], 109460)
            self.assertEqual(result["passes"][0]["fields"]["sunk"], "40")
            self.assertEqual([c["controls"] for c in result["fdp"]], [43, 4])
            with self.assertRaises(ValueError):
                hook_run(log, 18)
            log.write_text(log.read_text() * 2)
            with self.assertRaises(ValueError):
                hook_run(log, 17)

    def test_measurements_require_real_samples_and_matching_circuit(self):
        from hashlib import sha256
        with TemporaryDirectory() as d:
            root = Path(d)
            variants = {}
            for name in ("O2", "Ofast"):
                folder = root / name
                folder.mkdir()
                data = name.encode()
                (folder / "circuit.data").write_bytes(data)
                variants[name] = dict(sha256=sha256(data).hexdigest())
            (root / "variants.json").write_text(json.dumps(dict(variants=variants, failures={})))
            path = root / "measurements.json"
            samples = {"O2": {"mhz": [20, 19, 100]}, "Ofast": {"mhz": []}}
            path.write_text(json.dumps(samples))
            self.assertEqual(report(root)["fastest_measured"], [])
            samples["Ofast"]["mhz"] = [21, 22, 23]
            path.write_text(json.dumps(samples))
            self.assertEqual(report(root)["fastest_measured"], ["Ofast"])
            (root / "O2/circuit.data").write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "has changed"):
                report(root)

    def test_build_and_read_four_variants(self):
        with TemporaryDirectory() as d:
            root = Path(d)
            src = root / "example.v"
            src.write_text("module example(input a, output y);assign y=~a;endmodule")
            out = root / "cases"
            self.assertEqual(main(["sim-compare", str(src), "-o", str(out)]), 0)
            cases = json.loads((out / "variants.json").read_text())["variants"]
            self.assertEqual(set(cases), {"O2", "O2-field", "Ofast", "Ofast-field"})
            self.assertFalse(report(out)["fastest_measured"])
