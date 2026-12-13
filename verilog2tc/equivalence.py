"""
End-to-End Equivalence Verifier:
  1. Reconstructs a TCNetlist directly from the emitted binary `circuit.data`
     (verifying the ACTUAL routed wires, pin connectivity, and binary encoding!)
  2. Auto-generates a Verilog testbench and runs Icarus Verilog (`iverilog` + `vvp`)
     for N randomized + corner-case cycles.
  3. Compares every output port on every cycle:
       Verilog (iverilog) === Pre-route TC-IR === Round-tripped circuit.data!
"""
import os
import random
import subprocess
import tempfile

from .tc_binary import parse_circuit_v16
from .tc_geometry import check_geometry
from .tc_ir import TCNetlist
from .tc_validation import extract_netlist
from .yosys_frontend import TC_PRIMITIVE_SIM_V, detect_tool, win_to_wsl_path


def reconstruct_netlist_from_circuit_data(circuit_path: str, *, ignore_bodies=False) -> TCNetlist:
    """Rebuild the circuit from file geometry and explicit wire junctions."""
    from .tc_ram import decode_ram
    parsed = decode_ram(parse_circuit_v16(circuit_path))
    geometry = check_geometry(parsed["components"], parsed["wires"], allow_diagonal=True,
                              ignore_bodies=ignore_bodies)
    name = os.path.basename(os.path.dirname(circuit_path)) or "roundtrip"
    return extract_netlist(parsed, geometry, name)


def verify_against_iverilog(
    verilog_files: list[str],
    top_module: str,
    tc_ir: TCNetlist,
    circuit_path: str,
    clock_ports: set[str],
    cycles: int = 200,
    seed: int = 42,
    avoid_div_zero: bool = True,
    routed_netlist: TCNetlist | None = None,
    input_vectors: list[dict[str, int]] | None = None,
) -> dict:
    """
    Run `cycles` randomized + edge-case vectors through:
      1) Icarus Verilog (`iverilog` + `vvp`)
      2) Pre-route `tc_ir`
      3) Round-tripped binary `circuit_path`
    Assert 100% bit-exact agreement on every output port on every cycle!
    """
    iverilog_bin, use_wsl = detect_tool("iverilog")
    vvp_bin, _ = detect_tool("vvp")

    rt_netlist = routed_netlist if routed_netlist is not None else reconstruct_netlist_from_circuit_data(circuit_path)
    topo_ir = tc_ir.topo_order()
    topo_rt = rt_netlist.topo_order()

    in_ports = [(n["label"], n["bits"]) for n in tc_ir.nodes if n["kind"] == "cc_input"]
    out_ports = [(n["label"], n["bits"]) for n in tc_ir.nodes if n["kind"] == "cc_output"]
    if tc_ir.port_bundles:
        in_ports = [(p.name, p.width) for p in tc_ir.port_bundles.values() if p.direction == "input"]
        out_ports = [(p.name, p.width) for p in tc_ir.port_bundles.values() if p.direction == "output"]
        rt_netlist.port_bundles = tc_ir.port_bundles.copy()
    clk_name = next(iter(clock_ports), None)

    # Generate test vectors (deterministic seed + edge values)
    rng = random.Random(seed)
    vectors: list[dict[str, int]] = []
    if input_vectors is not None:
        vectors = [dict(vector) for vector in input_vectors]
        cycles = len(vectors)
    else:
        for cyc in range(cycles):
            vec = {}
            for pname, w in in_ports:
                mask = (1 << w) - 1
                if cyc == 0 and pname.lower() in ("rst", "reset", "srst"):
                    v = 1
                elif cyc < 4 and pname.lower() in ("rst", "reset", "srst"):
                    v = 0
                elif pname.lower() in ("rst", "reset", "srst"):
                    v = 1 if rng.random() < 0.08 else 0
                elif cyc == 0:
                    v = 0
                elif cyc == 1:
                    v = mask
                elif cyc == 2:
                    v = 1
                elif cyc == 3:
                    v = 1 << (w - 1)
                else:
                    v = rng.getrandbits(w) & mask
                if avoid_div_zero and v == 0 and pname.lower() in ("b", "divisor", "rhs") and w >= 4:
                    v = 1
                vec[pname] = v
            vectors.append(vec)

    # Run TC-IR and Round-tripped circuit.data simulators
    state_ir: dict[int, int] = {}
    state_rt: dict[int, int] = {}
    expected_outs: list[dict[str, int]] = []
    for cyc, vec in enumerate(vectors):
        out_ir, state_ir, _ = tc_ir.step_logical(vec, state_ir, topo=topo_ir)
        out_rt, state_rt, _ = rt_netlist.step_logical(vec, state_rt, topo=topo_rt)
        if out_ir != out_rt:
            raise AssertionError(
                f"Cycle {cyc}: TC-IR vs circuit.data MISMATCH!\n"
                f"  inputs={vec}\n  tc_ir={out_ir}\n  circuit.data={out_rt}"
            )
        expected_outs.append(out_rt)

    # Generate Verilog testbench and run iverilog/vvp
    with tempfile.TemporaryDirectory(prefix="verilog2tc_sim_") as tmpdir:
        sim_lib = os.path.join(tmpdir, "tc_sim_lib.v")
        tb_path = os.path.join(tmpdir, "tb.v")
        vvp_out = os.path.join(tmpdir, "sim.vvp")
        with open(sim_lib, "w", encoding="utf-8") as f:
            f.write(TC_PRIMITIVE_SIM_V)

        tb_lines = ["`timescale 1ns/1ps", "module tb;"]
        if clk_name:
            tb_lines.append(f"  reg {clk_name} = 0;")
        for pname, w in in_ports:
            tb_lines.append(f"  reg [{w - 1}:0] {pname} = 0;")
        for pname, w in out_ports:
            tb_lines.append(f"  wire [{w - 1}:0] {pname};")

        port_conns = []
        if clk_name:
            port_conns.append(f".{clk_name}({clk_name})")
        for pname, _ in in_ports:
            port_conns.append(f".{pname}({pname})")
        for pname, _ in out_ports:
            port_conns.append(f".{pname}({pname})")
        tb_lines.append(f"  {top_module} dut ({', '.join(port_conns)});")

        tb_lines.append("  initial begin")
        for cyc, vec in enumerate(vectors):
            for pname, w in in_ports:
                tb_lines.append(f"    {pname} = {w}'h{vec[pname]:x};")
            tb_lines.append("    #5;")
            fmt = " ".join(f"%h" for _ in out_ports)
            args = ", ".join(pname for pname, _ in out_ports)
            tb_lines.append(f'    $display("CYC {cyc} {fmt}", {args});')
            if clk_name:
                tb_lines.append(f"    {clk_name} = 1; #5; {clk_name} = 0; #5;")
            else:
                tb_lines.append("    #5;")
        tb_lines.append("    $finish;")
        tb_lines.append("  end")
        tb_lines.append("endmodule")

        with open(tb_path, "w", encoding="utf-8") as f:
            f.write("\n".join(tb_lines) + "\n")

        def fmt_p(p: str) -> str:
            return win_to_wsl_path(p) if use_wsl else os.path.abspath(p)

        iv_files = [fmt_p(sim_lib)] + [fmt_p(v) for v in verilog_files] + [fmt_p(tb_path)]
        if use_wsl:
            c1 = ["wsl", "-d", "Ubuntu", iverilog_bin, "-g2012", "-o", fmt_p(vvp_out)] + iv_files
            c2 = ["wsl", "-d", "Ubuntu", vvp_bin, fmt_p(vvp_out)]
        else:
            c1 = [iverilog_bin, "-g2012", "-o", vvp_out] + iv_files
            c2 = [vvp_bin, vvp_out]

        p1 = subprocess.run(c1, capture_output=True, text=True)
        if p1.returncode != 0:
            raise RuntimeError(f"iverilog compile failed:\n{p1.stdout}\n{p1.stderr}")
        p2 = subprocess.run(c2, capture_output=True, text=True)
        if p2.returncode != 0:
            raise RuntimeError(f"vvp simulation failed:\n{p2.stdout}\n{p2.stderr}")

        # Parse CYC lines and verify bit-exact match
        matched = 0
        for line in p2.stdout.splitlines():
            line = line.strip()
            if not line.startswith("CYC "):
                continue
            parts = line.split()
            cyc = int(parts[1])
            got = {}
            for idx, (pname, w) in enumerate(out_ports):
                raw_hex = parts[2 + idx]
                if "x" in raw_hex.lower() or "z" in raw_hex.lower():
                    raise AssertionError(
                        f"Cycle {cyc}: iverilog output '{pname}' has X/Z ({raw_hex}); "
                        f"inputs={vectors[cyc]}"
                    )
                got[pname] = int(raw_hex, 16) & ((1 << w) - 1)
            exp = expected_outs[cyc]
            if got != exp:
                raise AssertionError(
                    f"Cycle {cyc}: Verilog vs TC circuit.data MISMATCH!\n"
                    f"  inputs={vectors[cyc]}\n"
                    f"  verilog={got}\n"
                    f"  tc_data={exp}"
                )
            matched += 1

        assert matched == cycles, f"Expected {cycles} simulated cycles from vvp, got {matched}"

    return {"cycles_verified": matched, "outputs": len(out_ports), "inputs": len(in_ports)}
