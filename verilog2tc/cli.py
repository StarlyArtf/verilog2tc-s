"""
CLI entry point for `verilog2tc`:
  verilog2tc input.v [more.v ...] [-t TopModule] -o out_dir/circuit.data [--verify] [--cycles 200]
"""
import argparse
from dataclasses import replace
import json
import os
import re
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from collections import Counter

from .equivalence import verify_against_iverilog
from .tc_cost import parse_level, select_layout
from .tc_config_resolver import ConfigResolver, ResolvedConfig
from .tc_layout_config import HIERARCHY_MODES, LAYOUT_MODES, LayoutConfig, canonical_layout
from .tc_layout_debug import write_debug
from .tc_hierarchical import export_auto_hierarchy, export_hierarchy
from .tc_route import route_and_emit
from .tc_ram import SYNC_READ_MODES
from .tc_pin_constraints import MODES, OPTIONS
from .tc_primitives import DECODER_PIN
from .tech_map import map_yosys_to_tc
from .yosys_frontend import run_yosys_to_json


def compile_verilog_to_tc(
    verilog_files: list[str],
    output_path: str,
    top_module: str | None = None,
    description: str = "",
    custom_id: int | None = None,
    verify: bool = False,
    cycles: int = 200,
    verbose: bool = True,
    layout: str = "pcl",
    layout_config: LayoutConfig | None = None,
    layout_debug: bool = False,
    routing_debug: bool = False,
    export_svg: bool = False,
    debug_dir: str | None = None,
    config_metadata: ResolvedConfig | None = None,
    topology_feedback: bool | None = None,
    fallback: str | None = None,
    target: str = "foundry",
    pins: str | None = None,
    export_pins: str | None = None,
    reserve_tracks: bool = False,
    opt_level: int | str = 2,
    field_decode: bool = False,
    pin_mode: str | None = None,
    pin_policy: str = "strict",
    measure_player: bool = False,
    sync_read_overrides: dict[str, str] | None = None,
) -> dict:
    if not pins and (pin_mode or pin_policy != "strict"):
        raise ValueError("--pin-mode and --pin-policy require --pins")
    if verbose:
        print(f"[1/4] Yosys word-level elaboration: {', '.join(verilog_files)}")
    yosys_json, top = run_yosys_to_json(verilog_files, top_module=top_module, verbose=verbose)

    if verbose:
        print(f"[2/4] Tech-mapping module '{top}' -> native TC primitives...")
    tc_ir, clock_ports = map_yosys_to_tc(
        yosys_json, top, opt_level=opt_level, field_decode=field_decode,
        sync_read_overrides=sync_read_overrides,
    )
    kind_counts = Counter(n["kind"] for n in tc_ir.nodes if n["kind"] != DECODER_PIN)
    if verbose:
        summary = ", ".join(f"{k}:{v}" for k, v in sorted(kind_counts.items()))
        print(f"      TC-IR: {sum(kind_counts.values())} components ({summary})")
        if clock_ports:
            print(f"      Implicit global clock stripped: {sorted(clock_ports)}")

    out_file = output_path
    if os.path.isdir(out_file) or not out_file.endswith(".data"):
        out_file = os.path.join(out_file, "circuit.data")
    output = Path(out_file)
    if pins or export_pins:
        from .tc_pin_map import load_pins, pin_map, validate_pins
        if target != "foundry":
            raise ValueError("Pin maps require --target foundry")
        if export_pins and (Path(export_pins).suffix.lower() != ".json" or Path(export_pins).exists()):
            raise ValueError("--export-pins requires a new .json file")
    locked_pins = load_pins(pins, tc_ir, mode=pin_mode, policy=pin_policy) if pins else None
    diagnostics = None
    debug = None
    if layout_debug or routing_debug or export_svg:
        diagnostics = Path(debug_dir) if debug_dir else output.parent / "layout_debug"
        debug = {}
        debug["layout_mode"] = layout
        if config_metadata is not None:
            debug["config_metadata"] = config_metadata
        debug["wide_report"] = tc_ir.wide_report
        diagnostics.mkdir(parents=True, exist_ok=True)
        (diagnostics / "optimizer.json").write_text(
            json.dumps(tc_ir.optimizer_report, indent=2) + "\n", encoding="utf-8")
        (diagnostics / "yosys.json").write_text(
            json.dumps(yosys_json, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    temporary = None
    try:
        if verbose:
            print(f"[3/4] {target} flat placement + {layout} routing + TC v16 validation...")
        def route(candidate):
            trace = debug
            if debug is not None and getattr(tc_ir, "layout_baseline", None) is not None:
                trace = dict(debug, wide_report=candidate.wide_report)
            blob, stats = route_and_emit(
                candidate, custom_id=custom_id,
                description=description or f"Compiled from Verilog module {top} by verilog2tc",
                verbose=verbose, layout=layout, config=layout_config, debug=trace,
                topology_feedback=topology_feedback, fallback=fallback, target=target,
                **({"reserve_tracks": True} if reserve_tracks else {}),
                **({"locked_pins": locked_pins, "pin_policy": pin_policy} if pins else {}),
            )
            return blob, stats, trace

        tc_ir, blob, stats, debug = select_layout(tc_ir, route)
        cost = tc_ir.optimizer_report.get("cost", {})
        if (measure_player or debug is not None) and cost and "player" not in cost:
            from .tc_player_cost import estimate
            cost["player"] = estimate(tc_ir)
        if verbose and "player" in cost:
            model = cost["player"]
            if model["backend"] == "llvm-o2":
                print(f"      Player proxy: LLVM {model['llvm']} O2, "
                      f"{model['before']} -> {model['after']} IR instructions, work={model['work']}")
            else:
                print(f"      Structural cost only ({model['reason']})")
            if "fdp" in model:
                fdp = model["fdp"]
                print(f"      FDP estimate: cases={fdp['cases']}, controls={fdp['controls']}, "
                      f"score={fdp['score']}, linked_work={fdp['linked_work']}")
            if "lcm" in model:
                lcm = model["lcm"]
                print(f"      LCM estimate: branches={lcm['branches']}, "
                      f"candidates={lcm['candidates']}, work={lcm['work']}")
        if verbose and "layouts" in tc_ir.optimizer_report:
            print(f"      Cost selection: {tc_ir.optimizer_report['selected']} "
                  f"({tc_ir.optimizer_report['search']['profile']}, {len(tc_ir.nodes)} nodes)")
        kind_counts = Counter(n["kind"] for n in tc_ir.nodes if n["kind"] != DECODER_PIN)
        if diagnostics is not None:
            (diagnostics / "optimizer.json").write_text(
                json.dumps(tc_ir.optimizer_report, indent=2) + "\n", encoding="utf-8")
        stats["hierarchy"] = "flat"
        if target == "architecture" or "sram" in kind_counts or "sram_bank" in kind_counts:
            from .tc_binary import parse_circuit_bytes
            actual = parse_circuit_bytes(blob, legacy_fallback=False)
            kind_counts = Counter(c["kind"] for c in actual["components"])
        output.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=output.parent, suffix=".data.tmp", delete=False) as file:
            temporary = Path(file.name)
            file.write(blob)
        if verify:
            if verbose:
                print(f"[4/4] Equivalence verification ({cycles} cycles)...")
            routed = None
            if target == "architecture":
                from .tc_architecture import read_architecture
                board = parse_circuit_bytes(temporary.read_bytes(), legacy_fallback=False)
                routed, _ = read_architecture(tc_ir, board, ignore_bodies=layout == "pcl-ex")
            elif layout == "pcl-ex":
                from .equivalence import reconstruct_netlist_from_circuit_data
                routed = reconstruct_netlist_from_circuit_data(str(temporary), ignore_bodies=True)
            stats["verification"] = verify_against_iverilog(
                verilog_files=verilog_files, top_module=top, tc_ir=tc_ir,
                circuit_path=str(temporary), clock_ports=clock_ports, cycles=cycles, routed_netlist=routed,
            )
            if verbose:
                print(f"      VERIFIED across {stats['verification']['cycles_verified']} cycles.")
        if diagnostics is not None:
            write_debug(diagnostics, debug, tc_ir, layout=layout_debug,
                        routing=routing_debug, svg=export_svg)
        if export_pins:
            data = validate_pins(pin_map(blob), tc_ir)
            for name, spec in (locked_pins or {}).items():
                data[name].update({key: spec[key] for key in OPTIONS if key in spec})
            path = Path(export_pins)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2)
        temporary.replace(output)
    except (ValueError, AssertionError, RuntimeError, OSError) as error:
        if diagnostics is not None:
            write_debug(diagnostics, debug, tc_ir, layout=layout_debug,
                        routing=routing_debug, svg=export_svg, error=str(error))
        raise
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    stats["output_path"] = out_file
    stats["top_module"] = top
    stats["clock_ports"] = sorted(clock_ports)
    stats["kind_counts"] = dict(kind_counts)
    stats["wide_report"] = tc_ir.wide_report
    stats["optimizer"] = tc_ir.optimizer_report
    if verbose:
        if expansion := stats.get("canvas", {}).get("pin_expansion"):
            print(f"      Pin columns expanded by {expansion['left']} slots left, "
                  f"{expansion['right']} right. Check parent circuit connections.")
        elif (movement := stats.get("canvas", {}).get("pin_movement")) and movement["count"]:
            print(f"      Moved {movement['count']} pins by up to {movement['maximum']} slots. "
                  "Check parent circuit connections.")
        status = ("experimental: component bodies ignored, pin and wire checks passed"
                  if layout == "pcl-ex" else "0 DRC!")
        print(
            f"      Wrote {out_file} ({stats['bytes']} bytes, "
            f"{stats['components']} comps, {stats['wires']} wires, "
            f"{stats['width']}x{stats['height']} = {stats['area']} cells^2, {status})"
        )

    return stats


def _sync_read_memory(text: str) -> tuple[str, str]:
    name, separator, mode = text.partition("=")
    name = name.strip().lstrip("\\")
    if not separator or not name or mode not in SYNC_READ_MODES:
        raise argparse.ArgumentTypeError(
            f"expected MEMORY={{'|'.join(SYNC_READ_MODES)}}, got {text!r}"
        )
    return name, mode


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ("sim-compare", "sim-report"):
        from .sim_compare import main as sim_main
        return sim_main(argv[0], argv[1:])
    if argv and argv[0] == "reroute":
        from .structured_routing import main as reroute
        reroute(argv[1:], prog="verilog2tc reroute")
        return 0
    if argv and argv[0] == "compact":
        from .tc_channel_compaction import main as compact
        compact(argv[1:], prog="verilog2tc compact")
        return 0

    if argv and argv[0] == "compact-topology":
        from .tc_topology_compaction import main as compact_topology
        return compact_topology(argv[1:])

    ap = argparse.ArgumentParser(
        prog="verilog2tc",
        description="Compile Verilog RTL into Turing Complete v16 components or architecture boards (circuit.data).",
        epilog="Other commands: sim-compare, sim-report, reroute --help, compact --help, compact-topology --help.",
    )
    ap.add_argument("verilog", nargs="+", help="Input Verilog (.v/.sv) file(s)")
    ap.add_argument("-t", "--top", default=None, help="Top module name (default: auto-detect)")
    ap.add_argument("-o", "--output", required=True, help="Flat circuit.data file/folder or new hierarchical package directory")
    ap.add_argument("-d", "--desc", default="", help="Custom component description in Turing Complete")
    ap.add_argument("--wire-comments", "--pin-comments", action="store_true",
                    help="Label each exported wire with its signal name and bit width (default: off)")
    ap.add_argument("-v", "--verify", action="store_true", help="Verify equivalence against Icarus Verilog")
    ap.add_argument("-n", "--cycles", type=int, default=200, help="Number of cycles for --verify (default: 200)")
    ap.add_argument("-O", "--opt-level", type=parse_level, choices=(0, 1, 2, 3, "s", "fast"), default=2,
                    help="TC optimization: 0 baseline, 1 local simplification, 2 global (default), 3 balanced search, s size, fast estimated simulation work")
    ap.add_argument("-l", "--layout", type=canonical_layout, choices=LAYOUT_MODES, default="pcl",
                    help="Placement and routing strategy (default: pcl). PCL is Producer-Consumer Layout: it plans shared signal trunks before placing components. Experimental pcl-ex adds area-first pass-through packing with external I/O rails.")
    ap.add_argument("--fallback", choices=("strict", "local", "adaptive"),
                    help="Flat export recovery: same backend only, local repair, or backend switch")
    ap.add_argument("-s", "--layout-style", choices=("readable", "compact", "hierarchical"),
                    help="Layout objective (default: readable)")
    ap.add_argument("--objective", choices=("readable", "balanced", "compact"),
                    help="Quality objective; overrides --layout-style")
    ap.add_argument("--organization", choices=("adaptive", "flat", "hierarchical"),
                    help="Space organization strategy")
    ap.add_argument("--signal-organization",
                    choices=("adaptive", "component_driven", "backbone_driven"),
                    help="Topology signal organization strategy")
    ap.add_argument("--effort", choices=("fast", "normal", "thorough"),
                    help="Search effort: fast, normal (default), thorough")
    ap.add_argument("--target", choices=("foundry", "architecture"), default="foundry",
                    help="Export a placeable component (default) or standalone architecture board")
    ap.add_argument("--field-decode", action="store_true",
                    help="Share decoder comparisons and validity flags. With -Ofast, jointly optimize FDP and LCM")
    ap.add_argument("--hierarchy", choices=("flat", "preserve", "auto"), default="flat",
                    help="Flatten RTL (default), preserve RTL instances, or package automatic partitions")
    ap.add_argument("--sync-read-memory", action="append", default=[], type=_sync_read_memory,
                    metavar="MEMORY=MODE",
                    help="Select sram (registered read, default) or dram for one synchronous-read "
                         "array (repeatable); MEMORY is its Verilog/Yosys name, optionally "
                         "qualified as MODULE.MEMORY")
    ap.add_argument("-c", "--layout-config", help="JSON file with layout and routing settings")
    ap.add_argument("--reserve-tracks", action="store_true",
                    help="Reserve channel tracks for reroute and compact (-l pcl --debug)")
    ap.add_argument("--pins", help="Foundry pins from JSON, circuit.data or a hierarchy pin bundle")
    ap.add_argument("--module-pins", action="append", default=[], metavar="MODULE=FILE",
                    help="Constrain a hierarchical definition by module key (repeatable)")
    ap.add_argument("--pin-mode", choices=MODES,
                    help="Override the mode of all supplied pins, including circuit.data")
    ap.add_argument("--pin-policy", choices=("strict", "partial"),
                    help="Require all ports (default: strict) or place missing ports automatically")
    ap.add_argument("--export-pins", help="Save actual Foundry slots or a hierarchy pin bundle to a new JSON file")
    ap.add_argument("--layout-seed", type=int, help="Deterministic seed for stable component IDs")
    ap.add_argument("--layout-debug", action="store_true",
                    help="Write structure tree, constraints and placement candidate JSON")
    ap.add_argument("--routing-debug", action="store_true", help="Write channels, tracks and routed-net JSON")
    ap.add_argument("--export-svg", "--preview", action="store_true", help="Write an SVG layout preview")
    ap.add_argument("--debug", action="store_true", help="Write layout and routing diagnostics and SVG previews")
    ap.add_argument("--debug-dir", help="Directory for requested debug outputs")
    ap.add_argument("-q", "--quiet", action="store_true", help="Reduce log output")
    args = ap.parse_args(argv)
    if not (args.pins or args.module_pins) and (args.pin_mode or args.pin_policy):
        ap.error("--pin-mode and --pin-policy require --pins or --module-pins")
    package_hierarchy = args.hierarchy != "flat"
    if args.debug:
        args.layout_debug = args.routing_debug = args.export_svg = True

    try:
        resolved = ConfigResolver.resolve(
            mode=args.layout,
            json_path=args.layout_config,
            cli_overrides={
                "objective": args.objective,
                "organization": args.organization,
                "signal_organization": args.signal_organization,
                "effort": args.effort,
                "seed": args.layout_seed,
                "layout_style": args.layout_style,
            },
        )
        ConfigResolver.record_mode_usage(resolved, args.layout)
        config = replace(resolved.config, wire_comments=args.wire_comments)
        if args.cycles < 1:
            raise ValueError("--cycles must be positive")
        topology_feedback = args.layout == "topology" and not package_hierarchy
        if args.reserve_tracks and (package_hierarchy or args.layout != "pcl"):
            raise ValueError("--reserve-tracks requires -l pcl with --hierarchy flat")
        if args.module_pins and not package_hierarchy:
            raise ValueError("--module-pins requires --hierarchy preserve or auto")
        if package_hierarchy:
            if args.fallback:
                raise ValueError("--fallback applies to flat exports only")
            _compile_hierarchy(args, config)
            return 0
        compile_verilog_to_tc(
            verilog_files=args.verilog, output_path=args.output, top_module=args.top,
            description=args.desc, verify=args.verify, cycles=args.cycles, verbose=not args.quiet,
            layout=args.layout, layout_config=config, layout_debug=args.layout_debug,
            routing_debug=args.routing_debug, export_svg=args.export_svg, debug_dir=args.debug_dir,
            config_metadata=resolved, topology_feedback=topology_feedback, fallback=args.fallback,
            reserve_tracks=args.reserve_tracks, opt_level=args.opt_level, field_decode=args.field_decode,
            sync_read_overrides=dict(args.sync_read_memory),
            target=args.target, pins=args.pins, export_pins=args.export_pins,
            pin_mode=args.pin_mode, pin_policy=args.pin_policy or "strict",
        )
    except (ValueError, TypeError, AssertionError, RuntimeError, OSError) as error:
        print(f"verilog2tc: {error}", file=sys.stderr)
        return 1
    return 0



def _compile_hierarchy(args, config):
    from .tc_hierarchy_pins import HierarchyPins
    pins = HierarchyPins.load(args.pins, args.module_pins, mode=args.pin_mode,
                              policy=args.pin_policy or "strict")
    export_path = Path(args.export_pins).resolve() if args.export_pins else None
    if export_path and (export_path.suffix.lower() != ".json" or export_path.exists()):
        raise ValueError("--export-pins requires a new .json file")
    if args.layout not in HIERARCHY_MODES:
        raise ValueError(f"Packaged hierarchy supports {', '.join(HIERARCHY_MODES)}")
    if args.layout_debug or args.routing_debug or args.export_svg:
        raise ValueError("Hierarchical packages include hierarchy.json; flat-layout debug flags require a flat export")
    output = Path(args.output).resolve()
    if output.exists():
        raise FileExistsError(f"Choose a new package directory: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent, prefix=".verilog2tc-hierarchy-") as scratch:
        package = Path(scratch) / "package"
        automatic = args.hierarchy == "auto"
        design, top = run_yosys_to_json(args.verilog, args.top, verbose=not args.quiet, flatten=automatic)
        name = re.sub(r"[^A-Za-z0-9_-]+", "_", top)
        mapping = dict(opt_level=args.opt_level, field_decode=args.field_decode,
                       sync_read_overrides=dict(args.sync_read_memory))
        if automatic:
            reference, clocks = map_yosys_to_tc(design, top, **mapping)
            export = export_auto_hierarchy(reference, clocks, package, name, config,
                                           top_kind=args.target, layout_mode=args.layout, verbose=not args.quiet, pins=pins)
        else:
            export = export_hierarchy(design, top, package, name, config,
                                      top_kind=args.target, layout_mode=args.layout,
                                      pins=pins, **mapping)
        if args.verify:
            if not automatic:
                flat, _ = run_yosys_to_json(args.verilog, top, verbose=not args.quiet)
                reference, _ = map_yosys_to_tc(flat, top, **mapping)
            verify_against_iverilog(args.verilog, top, reference, str(export.top_path),
                                    export.clocks, cycles=args.cycles, routed_netlist=export.graph)
            if not args.quiet:
                print(f"Verified hierarchy against Verilog for {args.cycles} cycles.")
        if export_path:
            destination = (package / export_path.relative_to(output)
                           if export_path.is_relative_to(output) else export_path)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("x", encoding="utf-8") as stream:
                json.dump(export.pin_maps, stream, ensure_ascii=False, indent=2)
        package.rename(output)
    if not args.quiet:
        print(f"Exported {export.top_kind} top and {len(export.definitions)} Foundry definitions to {output}")


if __name__ == "__main__":
    sys.exit(main())
