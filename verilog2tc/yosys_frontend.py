"""
Yosys Frontend for verilog2tc:
  - Auto-detects native `yosys` or WSL2 Ubuntu `yosys`
  - Provides built-in blackbox declarations for TC-specific hardware primitives
    (`tc_clz`, `tc_ctz`, `tc_rol`, `tc_ror`, `tc_counter`, `tc_switch`)
  - Runs word-level elaboration (NO gate-level `synth`/`abc`!) and returns Yosys JSON
"""
import json
import os
import shutil
import subprocess
import tempfile

# Built-in Verilog blackbox declarations for optional direct TC primitive instantiation.
# Users can ALSO write pure standard Verilog — tech_map automatically matches
# inc, neg, nand, nor, xnor, rol, ror, counter, mux, switch, etc.!
TC_PRIMITIVE_LIB_V = r"""
(* blackbox *)
module tc_clz #(parameter W = 32) (
    input  [W-1:0] a,
    output [W-1:0] y
);
endmodule

(* blackbox *)
module tc_ctz #(parameter W = 32) (
    input  [W-1:0] a,
    output [W-1:0] y
);
endmodule

(* blackbox *)
module tc_rol #(parameter W = 32, parameter SW = 8) (
    input  [W-1:0]  a,
    input  [SW-1:0] sh,
    output [W-1:0]  y
);
endmodule

(* blackbox *)
module tc_ror #(parameter W = 32, parameter SW = 8) (
    input  [W-1:0]  a,
    input  [SW-1:0] sh,
    output [W-1:0]  y
);
endmodule

(* blackbox *)
module tc_counter #(parameter W = 32) (
    input          clk,
    input          load_en,
    input  [W-1:0] load_val,
    output [W-1:0] q
);
endmodule

(* blackbox *)
module tc_switch #(parameter W = 32) (
    input          en,
    input  [W-1:0] a,
    output [W-1:0] y
);
endmodule
"""

# Behavioral simulation models of the same TC primitives (for Icarus Verilog equivalence testing!)
TC_PRIMITIVE_SIM_V = r"""
module tc_clz #(parameter W = 32) (
    input  [W-1:0] a,
    output [W-1:0] y
);
    function [W-1:0] calc_clz(input [W-1:0] v);
        integer i;
        begin
            calc_clz = W;
            for (i = W - 1; i >= 0; i = i - 1) begin
                if (v[i] && calc_clz == W)
                    calc_clz = (W - 1) - i;
            end
        end
    endfunction
    assign y = calc_clz(a);
endmodule

module tc_ctz #(parameter W = 32) (
    input  [W-1:0] a,
    output [W-1:0] y
);
    function [W-1:0] calc_ctz(input [W-1:0] v);
        integer i;
        begin
            calc_ctz = W;
            for (i = 0; i < W; i = i + 1) begin
                if (v[i] && calc_ctz == W)
                    calc_ctz = i;
            end
        end
    endfunction
    assign y = calc_ctz(a);
endmodule

module tc_rol #(parameter W = 32, parameter SW = 8) (
    input  [W-1:0]  a,
    input  [SW-1:0] sh,
    output [W-1:0]  y
);
    wire [SW-1:0] s = sh % W;
    assign y = (s == 0) ? a : ((a << s) | (a >> (W - s)));
endmodule

module tc_ror #(parameter W = 32, parameter SW = 8) (
    input  [W-1:0]  a,
    input  [SW-1:0] sh,
    output [W-1:0]  y
);
    wire [SW-1:0] s = sh % W;
    assign y = (s == 0) ? a : ((a >> s) | (a << (W - s)));
endmodule

module tc_counter #(parameter W = 32) (
    input              clk,
    input              load_en,
    input      [W-1:0] load_val,
    output reg [W-1:0] q
);
    initial q = 0;
    always @(posedge clk) begin
        if (load_en) q <= load_val;
        else         q <= q + 1'b1;
    end
endmodule

module tc_switch #(parameter W = 32) (
    input          en,
    input  [W-1:0] a,
    output [W-1:0] y
);
    assign y = en ? a : {W{1'b0}};
endmodule
"""


def win_to_wsl_path(path: str) -> str:
    """Convert an absolute Windows path (e.g. D:\\foo\\bar) to /mnt/d/foo/bar."""
    ap = os.path.abspath(path)
    drive, rest = os.path.splitdrive(ap)
    if drive:
        d = drive[0].lower()
        r = rest.replace("\\", "/")
        return f"/mnt/{d}{r}"
    return ap.replace("\\", "/")


def detect_tool(name: str) -> tuple[str, bool]:
    """
    Find a CLI tool (`yosys`, `iverilog`, `vvp`):
    Returns (cmd_prefix_or_path, use_wsl).
    """
    native = shutil.which(name)
    if native:
        return native, False
    # Check WSL2 Ubuntu
    if os.name == "nt" and shutil.which("wsl"):
        p = subprocess.run(
            ["wsl", "-d", "Ubuntu", "which", name],
            capture_output=True, text=True,
        )
        if p.returncode == 0 and p.stdout.strip():
            return p.stdout.strip(), True
    raise FileNotFoundError(
        f"Tool '{name}' not found in PATH or WSL2 Ubuntu. "
        f"Install via: wsl -d Ubuntu sudo apt-get install -y yosys iverilog"
    )


def run_yosys_to_json(
    verilog_files: list[str],
    top_module: str | None = None,
    verbose: bool = False,
    flatten: bool = True,
) -> tuple[dict, str]:
    """
    Elaborate Verilog source file(s) with Yosys into a word-level JSON netlist.
    Returns (yosys_json_dict, resolved_top_module_name).
    """
    yosys_bin, use_wsl = detect_tool("yosys")

    with tempfile.TemporaryDirectory(prefix="verilog2tc_") as tmpdir:
        lib_path = os.path.join(tmpdir, "tc_primitives_lib.v")
        json_path = os.path.join(tmpdir, "design.json")
        ys_path = os.path.join(tmpdir, "synth.ys")
        with open(lib_path, "w", encoding="utf-8") as f:
            f.write(TC_PRIMITIVE_LIB_V)

        def fmt_path(p: str) -> str:
            return win_to_wsl_path(p) if use_wsl else os.path.abspath(p).replace("\\", "/")

        lines = [f'read_verilog -sv "{fmt_path(lib_path)}"']
        for vf in verilog_files:
            lines.append(f'read_verilog -sv "{fmt_path(vf)}"')

        if top_module:
            lines.append(f"hierarchy -check -top {top_module}")
        else:
            lines.append("hierarchy -check -auto-top")

        # Word-level elaboration ONLY — preserve $add, $mul, $div, $mod, $mux, $dff, etc.!
        if flatten:
            lines.append("flatten")
        lines.extend([
            "proc",
            "opt_expr",
            "opt_clean",
            "opt_muxtree",
            "opt_reduce",
            "opt_dff",
            "opt_clean",
            f'write_json "{fmt_path(json_path)}"',
        ])

        with open(ys_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

        if use_wsl:
            cmd = ["wsl", "-d", "Ubuntu", yosys_bin, "-q", "-s", fmt_path(ys_path)]
        else:
            cmd = [yosys_bin, "-q", "-s", ys_path]

        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(
                f"Yosys elaboration failed (exit {proc.returncode}):\n"
                f"{proc.stdout}\n{proc.stderr}"
            )
        if verbose and proc.stdout.strip():
            print(proc.stdout.strip())

        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)

    # Identify top module
    modules = data.get("modules", {})
    resolved_top = top_module
    if not resolved_top:
        for mname, mdef in modules.items():
            if mdef.get("attributes", {}).get("top") in (1, "00000000000000000000000000000001"):
                resolved_top = mname
                break
        if not resolved_top:
            non_bb = [m for m, d in modules.items() if not d.get("attributes", {}).get("blackbox")]
            if len(non_bb) == 1:
                resolved_top = non_bb[0]
            else:
                raise ValueError(f"Could not determine top module from {list(modules.keys())}; pass --top")

    if resolved_top not in modules:
        raise ValueError(f"Top module '{resolved_top}' not found in Yosys output: {list(modules.keys())}")
    return data, resolved_top
