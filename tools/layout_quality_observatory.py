"""Generate the stage-1 layout quality observatory report."""

from __future__ import annotations

import argparse
from dataclasses import replace
import hashlib
from html import escape
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.benchmark_topology_builtins import DESIGNS
from verilog2tc.equivalence import verify_against_iverilog
from verilog2tc.tc_config_resolver import ConfigResolver
from verilog2tc.tc_layout_observatory import observe_layouts
from verilog2tc.tc_layout_quality import measure_physical_layout
from verilog2tc.tc_layout_quality_report import write_quality_report
from verilog2tc.tc_route import route_and_emit
from verilog2tc.tech_map import map_yosys_to_tc
from verilog2tc.yosys_frontend import run_yosys_to_json


RTL_CASES = {
    "rv32i_alu": ("examples/rv32i_hierarchical.v", "rv32i_alu"),
    "bitops": ("tests/test_bitops.v", "bitops_unit"),
    "counter": ("tests/test_counter_fsm.v", "counter_fsm"),
    "alu": ("tests/test_alu.v", "full_alu"),
    "wide": ("tests/wide_vector_alu.v", "ALU"),
    "rv32i": ("examples/rv32i.v", "rv32i"),
}


def _json_safe(value):
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix+".tmp")
    temporary.write_text(
        json.dumps(_json_safe(value), indent=2)+"\n", encoding="utf-8"
    )
    temporary.replace(path)


def _write_progress(path, stage, **extra):
    _write_json(path, {"stage": stage, "updated": time.time(), **extra})


def classify_task_failure(requested_layout, error):
    text = str(error).lower()
    if "timeout" in text or "timed out" in text:
        return "timeout"
    if requested_layout == "topology_post" or "postprocess" in text:
        return "postprocessing_failed"
    if any(word in text for word in (
        "geometryerror", "collision", "lvs", "drc", "readback",
        "validation", "unconnected", "mismatch",
    )):
        return "validation_failed"
    if any(word in text for word in (
        "route failed", "routing", "maze", "cannot route", "could not reconnect",
        "no legal complete layout",
    )):
        return "routing_failed"
    if any(word in text for word in (
        "cannot place", "placement", "floorplan", "blocked pin", "legalize",
    )):
        return "placement_failed"
    if "fallback" in text:
        return "fallback_failed"
    return "placement_failed"


def load_completed_task(result_path, *, requested_layout, expected_signature=None):
    result_path = Path(result_path)
    if not result_path.exists():
        return None
    try:
        result = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if result.get("status") not in {"ok", "partial"}:
        return None
    if result.get("requested_layout") != requested_layout:
        return None
    signature_path = result_path.parent/"signature.txt"
    if expected_signature is not None:
        if not signature_path.exists() or signature_path.read_text(
            encoding="utf-8"
        ).strip() != expected_signature:
            return None
    board = result_path.parent/result.get("board_file", "circuit.data")
    if not board.exists():
        return None
    return result


def run_worker_process(command, *, timeout, result_path, progress_path):
    result_path, progress_path = Path(result_path), Path(progress_path)
    try:
        process = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=max(0.01, timeout),
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        progress = {}
        if progress_path.exists():
            try:
                progress = json.loads(progress_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        partial = {}
        if result_path.exists():
            try:
                partial = json.loads(result_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        result = {
            **partial,
            "status": partial.get("status", "failed"),
            "failure_stage": "timeout",
            "last_completed_stage": progress.get("stage"),
            "error": f"task exceeded {timeout:.3f}s observer budget",
            "timed_out": True,
            "elapsed_seconds": timeout,
        }
        _write_json(result_path, result)
        return result
    if result_path.exists():
        try:
            result = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            result = None
        if result is not None:
            return result
    progress = {}
    if progress_path.exists():
        try:
            progress = json.loads(progress_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    message = process.stderr.strip() or process.stdout.strip() or (
        f"worker exited with {process.returncode}"
    )
    result = {
        "status": "failed",
        "failure_stage": classify_task_failure("worker", message),
        "last_completed_stage": progress.get("stage"),
        "error": message,
    }
    _write_json(result_path, result)
    return result


def load_case(name):
    if name in DESIGNS:
        return {
            "name": name,
            "graph": DESIGNS[name](),
            "rtl": [],
            "top": None,
            "clocks": set(),
        }
    path, top = RTL_CASES[name]
    design, resolved_top = run_yosys_to_json(
        [str(ROOT/path)], top_module=top, verbose=False,
    )
    graph, clocks = map_yosys_to_tc(design, resolved_top)
    return {
        "name": name,
        "graph": graph,
        "rtl": [str(ROOT/path)],
        "top": top,
        "clocks": set(clocks),
    }


def _verify_variants(case, directory, cycles):
    for name, variant in directory["variants"].items():
        circuit = (
            Path(directory["_path"])/"variants"/name/"circuit.data"
        )
        if not case["rtl"] or variant.get("unavailable") or not circuit.exists():
            continue
        try:
            result = verify_against_iverilog(
                case["rtl"], case["top"], case["graph"], str(circuit),
                case["clocks"], cycles=cycles,
            )
            variant["validation_status"]["finite_cycle_simulation"] = {
                "status": "pass",
                "cycles": result["cycles_verified"],
                "kind": "finite_cycle_simulation",
            }
        except Exception as error:
            variant["validation_status"]["finite_cycle_simulation"] = {
                "status": "fail",
                "cycles": cycles,
                "kind": "finite_cycle_simulation",
                "error": f"{type(error).__name__}: {error}",
            }


def _spacing_comparison(graph, config):
    rows = {}
    modes = {
        "adaptive": config.geometry,
        "fixed_minimum": replace(
            config.geometry, adaptive_space=False, preferred_component_gap=1,
        ),
        "fixed_medium": replace(
            config.geometry, adaptive_space=False, preferred_component_gap=2,
        ),
        "fixed_preferred": replace(
            config.geometry, adaptive_space=False,
            preferred_component_gap=config.geometry.preferred_component_gap,
        ),
    }
    for name, geometry in modes.items():
        candidate = replace(config, geometry=geometry)
        debug = {}
        try:
            blob, stats = route_and_emit(
                graph, layout="topology", config=candidate,
                debug=debug, verbose=False,
            )
            from verilog2tc.tc_binary import parse_circuit_bytes

            board = parse_circuit_bytes(blob)
            rows[name] = {
                "selected": stats["layout"],
                "metrics": measure_physical_layout(graph, board),
                "spacing": debug.get("topology", {}).get("spacing"),
            }
        except Exception as error:
            rows[name] = {
                "selected": None,
                "error": f"{type(error).__name__}: {error}",
            }
    return rows


def _isolated_spacing_comparison(
    case_name, graph, config, case_dir, *, task_timeout, deadline,
):
    rows = {}
    modes = {
        "fixed_minimum": replace(
            config.geometry, adaptive_space=False, preferred_component_gap=1,
        ),
        "fixed_medium": replace(
            config.geometry, adaptive_space=False, preferred_component_gap=2,
        ),
        "fixed_preferred": replace(
            config.geometry, adaptive_space=False,
            preferred_component_gap=config.geometry.preferred_component_gap,
        ),
    }
    from verilog2tc.tc_binary import parse_circuit_bytes

    for name, geometry in modes.items():
        remaining = min(task_timeout, deadline-time.monotonic())
        if remaining <= 0:
            rows[name] = {
                "selected": None,
                "failure_stage": "timeout",
                "error": "case or benchmark budget exhausted",
            }
            continue
        task_dir = case_dir/"tasks"/f"spacing_{name}"
        task_dir.mkdir(parents=True, exist_ok=True)
        config_path = task_dir/"config.json"
        _write_json(
            config_path,
            _public_config_document(replace(config, geometry=geometry)),
        )
        result = run_worker_process(
            [
                sys.executable, str(Path(__file__).resolve()),
                "--worker", "--case", case_name, "--layout", "topology",
                "--config", str(config_path), "--output", str(task_dir),
                "--progress", str(task_dir/"progress.json"), "--skip-post",
            ],
            timeout=remaining,
            result_path=task_dir/"result.json",
            progress_path=task_dir/"progress.json",
        )
        board_path = task_dir/result.get("board_file", "circuit.data")
        if board_path.exists():
            board = parse_circuit_bytes(board_path.read_bytes())
            rows[name] = {
                "selected": result.get("selected_layout"),
                "metrics": measure_physical_layout(graph, board),
                "spacing": result.get("topology_trace", {}).get("spacing"),
                "elapsed_seconds": result.get("elapsed_seconds"),
                "failure_stage": result.get("failure_stage"),
            }
        else:
            rows[name] = {
                "selected": None,
                "error": result.get("error"),
                "failure_stage": result.get("failure_stage"),
                "elapsed_seconds": result.get("elapsed_seconds"),
            }
    return rows


def _public_config_document(config):
    document = config.to_dict()
    routing = document["optimization"].get("routing", {})
    document["optimization"]["routing"] = {
        "weights": routing.get("weights", {}),
    }
    return document


def _worker_main(argv):
    parser = argparse.ArgumentParser(prog="layout-quality-worker")
    parser.add_argument("--case", required=True)
    parser.add_argument("--layout", choices=("channels", "topology"), required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--progress", type=Path, required=True)
    parser.add_argument("--skip-post", action="store_true")
    args = parser.parse_args(argv)
    args.output.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    resolved = ConfigResolver.resolve(
        mode=args.layout, json_path=args.config,
    )
    _write_progress(args.progress, "frontend")
    try:
        if args.case in DESIGNS:
            graph = DESIGNS[args.case]()
        else:
            path, top = RTL_CASES[args.case]
            design, resolved_top = run_yosys_to_json(
                [str(ROOT/path)], top_module=top, verbose=False,
            )
            _write_progress(args.progress, "mapping")
            graph, _ = map_yosys_to_tc(design, resolved_top)
    except Exception as error:
        stage = (
            "frontend_failed" if "run_yosys" in repr(error).lower()
            or "yosys" in str(error).lower() else "mapping_failed"
        )
        result = {
            "status": "failed",
            "requested_layout": args.layout,
            "failure_stage": stage,
            "last_completed_stage": (
                "frontend" if stage == "mapping_failed" else None
            ),
            "error": f"{type(error).__name__}: {error}",
            "elapsed_seconds": time.perf_counter()-started,
            "fallback_chain": [],
        }
        _write_json(args.output/"result.json", result)
        return 1
    _write_progress(args.progress, "layout")
    debug = {}
    try:
        blob, stats = route_and_emit(
            graph, layout=args.layout, config=resolved.config,
            debug=debug, verbose=False,
        )
    except Exception as error:
        result = {
            "status": "failed",
            "requested_layout": args.layout,
            "failure_stage": classify_task_failure(args.layout, error),
            "last_completed_stage": "layout",
            "error": f"{type(error).__name__}: {error}",
            "elapsed_seconds": time.perf_counter()-started,
            "fallback_chain": _json_safe(debug.get("rejected", [])),
        }
        _write_json(args.output/"result.json", result)
        return 0
    circuit = args.output/"circuit.data"
    circuit.write_bytes(blob)
    topology_trace = _json_safe(debug.get("topology", {}))
    layout_seconds = time.perf_counter()-started
    result = {
        "status": "ok",
        "requested_layout": args.layout,
        "selected_layout": stats.get("layout"),
        "stats": _json_safe(stats),
        "topology_trace": topology_trace,
        "board_file": circuit.name,
        "layout_seconds": layout_seconds,
        "elapsed_seconds": layout_seconds,
        "last_completed_stage": "layout",
        "postprocessing": {},
    }
    _write_json(args.output/"result.json", result)
    if args.skip_post or args.layout != "topology" or not str(stats.get("layout", "")).startswith(
        "topology"
    ):
        _write_progress(args.progress, "done")
        return 0
    _write_progress(args.progress, "postprocessing")
    from verilog2tc.tc_binary import parse_circuit_bytes
    from verilog2tc.tc_layout_observatory import _build_stage
    from verilog2tc.tc_layout_quality_report import _circuit_bytes
    from verilog2tc.tc_local_geometry import optimize_local_geometry
    from verilog2tc.tc_structure import recognize

    board = parse_circuit_bytes(blob)
    recognition = recognize(graph)
    debug["recognition"] = recognition
    try:
        stage = _build_stage(
            graph, recognition, resolved.config, board, debug,
        )
        stages, trace = optimize_local_geometry(
            graph, recognition, stage, resolved.config,
        )
        outputs = {}
        for name, stage_name in (
            ("topology_local", "local_reordering"),
            ("topology_2d", "two_dimensional_compaction"),
        ):
            chosen = stages[stage_name]
            filename = f"{name}.data"
            (args.output/filename).write_bytes(_circuit_bytes(chosen.board))
            outputs[name] = {
                "status": "ok",
                "board_file": filename,
                "elapsed_seconds": time.perf_counter()-started,
            }
        result["postprocessing"] = outputs
        result["postprocessing_trace"] = _json_safe(trace)
    except Exception as error:
        result["status"] = "partial"
        result["postprocessing_failure_stage"] = (
            "timeout" if isinstance(error, TimeoutError)
            else "postprocessing_failed"
        )
        result["postprocessing_error"] = f"{type(error).__name__}: {error}"
        result["postprocessing"] = {
            "topology_local": {
                "status": "failed",
                "error": result["postprocessing_error"],
            },
            "topology_2d": {
                "status": "dependency_unavailable",
                "error": "topology_local did not complete",
            },
        }
    result["elapsed_seconds"] = time.perf_counter()-started
    result["last_completed_stage"] = (
        "postprocessing" if result["status"] == "partial" else "done"
    )
    _write_json(args.output/"result.json", result)
    _write_progress(args.progress, result["last_completed_stage"])
    return 0


def _failed_variant(
    requested, stage, error, elapsed=0.0, *,
    last_completed_stage=None, fallback_chain=(),
):
    return {
        "requested_layout": requested,
        "actual_placement_strategy": None,
        "actual_routing_strategy": None,
        "topology_completion": (
            "not_applicable" if requested == "channels" else "unavailable"
        ),
        "local_fallbacks": [],
        "whole_circuit_fallback": None,
        "skeleton_status": {"overall_status": "unavailable"},
        "postprocessing_history": [],
        "validation_status": {
            "drc": "not_run", "lvs": "not_run", "readback": "not_run",
            "finite_cycle_simulation": "not_run",
        },
        "stage_seconds": elapsed,
        "cumulative_seconds": elapsed,
        "metrics": None,
        "unavailable": error,
        "failure_stage": stage,
        "last_completed_stage": last_completed_stage,
        "fallback_chain": list(fallback_chain),
        "_board": None,
        "_debug": {},
    }


def _assemble_task_report(graph, case_dir, task_results):
    from verilog2tc.tc_binary import parse_circuit_bytes
    from verilog2tc.tc_layout_observatory import _variant
    from verilog2tc.tc_structure import recognize

    recognition = recognize(graph)
    variants = {}
    channels = task_results["channels"]
    channel_board = None
    if channels.get("board_file"):
        channel_path = case_dir/"tasks"/"channels"/channels["board_file"]
        if channel_path.exists():
            channel_board = parse_circuit_bytes(channel_path.read_bytes())
    if channel_board is not None and channels.get("status") in {"ok", "partial"}:
        variants["channels"] = _variant(
            graph, channel_board, channels.get("stats", {}),
            {"recognition": recognition, "topology": {}},
            requested="channels",
            stage_seconds=channels.get("layout_seconds", channels.get("elapsed_seconds", 0)),
            cumulative=channels.get("elapsed_seconds", 0),
        )
        variants["channels"]["_board"] = channel_board
        variants["channels"]["_debug"] = {"recognition": recognition, "topology": {}}
    else:
        variants["channels"] = _failed_variant(
            "channels", channels.get("failure_stage", "placement_failed"),
            channels.get("error", "channels unavailable"),
            channels.get("elapsed_seconds", 0),
            last_completed_stage=channels.get("last_completed_stage"),
            fallback_chain=channels.get("fallback_chain", ()),
        )

    topology = task_results["topology"]
    topology_trace = topology.get("topology_trace", {})
    top_board = None
    if topology.get("board_file"):
        top_path = case_dir/"tasks"/"topology"/topology["board_file"]
        if top_path.exists():
            top_board = parse_circuit_bytes(top_path.read_bytes())
    top_debug = {
        "recognition": recognition,
        "topology": topology_trace,
        "trace": {"topology": topology_trace},
    }
    if top_board is not None and topology.get("status") in {"ok", "partial"}:
        variants["topology"] = _variant(
            graph, top_board, topology.get("stats", {}), top_debug,
            requested="topology",
            stage_seconds=topology.get(
                "layout_seconds", topology.get("elapsed_seconds", 0)
            ),
            cumulative=topology.get("layout_seconds", topology.get("elapsed_seconds", 0)),
        )
        variants["topology"]["_board"] = top_board
        variants["topology"]["_debug"] = top_debug
        if topology.get("timed_out"):
            variants["topology"]["local_fallbacks"].append({
                "stage": "postprocessing",
                "scope": "topology_local",
                "reason": "timeout",
            })
    else:
        variants["topology"] = _failed_variant(
            "topology", topology.get("failure_stage", "placement_failed"),
            topology.get("error", "topology unavailable"),
            topology.get("elapsed_seconds", 0),
            last_completed_stage=topology.get("last_completed_stage"),
            fallback_chain=topology.get("fallback_chain", ()),
        )

    independent = variants["topology"].get("independent")
    if not independent:
        for name in ("topology_local", "topology_2d"):
            variants[name] = _failed_variant(
                name, "dependency_unavailable",
                "topology initial layout unavailable",
            )
    else:
        post = topology.get("postprocessing", {})
        cumulative_base = topology.get(
            "layout_seconds", topology.get("elapsed_seconds", 0)
        )
        for name, history in (
            ("topology_local", ["sink_driven", "fork_join_folding", "local_reordering"]),
            ("topology_2d", [
                "sink_driven", "fork_join_folding", "local_reordering",
                "two_dimensional_compaction",
            ]),
        ):
            entry = post.get(name, {})
            board_path = case_dir/"tasks"/"topology"/entry.get("board_file", "")
            if entry.get("status") == "ok" and board_path.exists():
                board = parse_circuit_bytes(board_path.read_bytes())
                variants[name] = _variant(
                    graph, board, topology.get("stats", {}), top_debug,
                    requested=name,
                    stage_seconds=max(
                        0, topology.get("elapsed_seconds", 0)-cumulative_base
                    ),
                    cumulative=topology.get("elapsed_seconds", 0),
                    postprocessing_history=history,
                )
                variants[name]["_board"] = board
                variants[name]["_debug"] = top_debug
            else:
                failure_stage = (
                    (
                        "dependency_unavailable"
                        if entry.get("status") == "dependency_unavailable"
                        else topology.get("postprocessing_failure_stage")
                    )
                    or entry.get("status")
                    or "dependency_unavailable"
                )
                error = (
                    topology.get("postprocessing_error")
                    or entry.get("error")
                    or f"{name} dependency unavailable"
                )
                variants[name] = _failed_variant(
                    name, failure_stage, error,
                    topology.get("elapsed_seconds", 0),
                )
                variants[name]["postprocessing_history"] = history
    return {
        "variants": variants,
        "summary": {
            "variant_order": ["channels", "topology", "topology_local", "topology_2d"],
            "independent_topology": bool(independent),
            "whole_circuit_fallback": variants["topology"].get(
                "whole_circuit_fallback"
            ),
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--case", action="append", choices=sorted(set(DESIGNS) | set(RTL_CASES)),
        default=[],
        help="Case to run; repeatable. Default: all builtins.",
    )
    parser.add_argument(
        "-o", "--output", type=Path,
        default=ROOT/"out/layout-quality/final",
    )
    parser.add_argument("-c", "--layout-config")
    parser.add_argument("--effort", choices=("fast", "normal", "thorough"))
    parser.add_argument("--layout-seed", type=int)
    parser.add_argument("-n", "--cycles", type=int, default=200)
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--spacing-comparison", action="store_true")
    parser.add_argument("--affinity-matrix", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--macro-matrix", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--skeleton-matrix", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--feedback-matrix", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--feedback-promotion", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--task-timeout", type=float, default=120.0)
    parser.add_argument("--case-timeout", type=float, default=600.0)
    parser.add_argument("--benchmark-timeout", type=float, default=1800.0)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    resolved = ConfigResolver.resolve(
        mode="topology",
        json_path=args.layout_config,
        cli_overrides={"effort": args.effort, "seed": args.layout_seed},
    )
    ConfigResolver.record_mode_usage(resolved, "topology")
    selected = args.case or sorted(DESIGNS)
    if args.feedback_matrix:
        if args.layout_config or args.effort or args.layout_seed is not None:
            parser.error("The Stage 4.5 matrix uses the frozen effective configuration")
        if args.output == ROOT/"out/layout-quality/final":
            args.output = ROOT/"out/layout-quality/stage45-final"
        from tools.feedback_observatory import run_matrix
        return run_matrix(args, resolved.config, load_case, _verify_variants)
    if args.skeleton_matrix:
        if args.layout_config or args.effort or args.layout_seed is not None:
            parser.error("The Stage 4 matrix uses the frozen Stage 3 effective configuration")
        if args.output == ROOT/"out/layout-quality/final":
            args.output = ROOT/"out/layout-quality/stage4-final"
        from tools.skeleton_observatory import run_matrix
        return run_matrix(args, resolved.config, load_case, _verify_variants)
    if args.macro_matrix:
        from tools.macro_observatory import run_matrix
        return run_matrix(args, resolved.config, load_case, _verify_variants)
    if args.affinity_matrix:
        from tools.affinity_observatory import run_affinity_matrix
        return run_affinity_matrix(
            args, resolved.config, args.case or [
                "chain", "full_adder", "fanout", "mux8", "register_bank", "ripple4",
                "counter", "bitops", "wide",
            ], load_case=load_case, verify=_verify_variants,
            failed_variant=_failed_variant, classify_failure=classify_task_failure,
            write_json=_write_json,
        )
    args.output.mkdir(parents=True, exist_ok=True)
    config_path = args.output/"effective_config.json"
    _write_json(config_path, _public_config_document(resolved.config))
    aggregate = {
        "effective_config": resolved.debug_dict(layout_mode="topology"),
        "cases": {},
    }
    benchmark_deadline = time.monotonic()+args.benchmark_timeout
    config_signature = hashlib.sha256(
        json.dumps(
            _public_config_document(resolved.config),
            sort_keys=True, separators=(",", ":"),
        ).encode()
    ).hexdigest()
    for case_name in selected:
        print(f"[layout-quality] {case_name}", flush=True)
        case_dir = args.output/case_name
        case_signature = hashlib.sha256(
            f"{case_name}:{config_signature}".encode()
        ).hexdigest()
        signature_path = case_dir/"signature.txt"
        signature_matches = (
            signature_path.exists()
            and signature_path.read_text(encoding="utf-8").strip() == case_signature
        )
        if (not args.force and (case_dir/"report.json").exists()
                and signature_matches):
            print(f"  resume: existing report for {case_name}", flush=True)
            aggregate["cases"][case_name] = {
                "report": f"{case_name}/index.html",
                "json": f"{case_name}/report.json",
                "resumed": True,
            }
            continue
        case_started = time.monotonic()
        case_deadline = min(benchmark_deadline, case_started+args.case_timeout)
        try:
            case = load_case(case_name)
        except Exception as error:
            stage = (
                "frontend_failed"
                if "yosys" in f"{type(error).__name__}: {error}".lower()
                else "mapping_failed"
            )
            observed = {
                "variants": {
                    name: _failed_variant(
                        name, stage, f"{type(error).__name__}: {error}"
                    )
                    for name in ("channels", "topology", "topology_local", "topology_2d")
                },
                "summary": {
                    "variant_order": [
                        "channels", "topology", "topology_local", "topology_2d",
                    ]
                },
            }
            case_dir.mkdir(parents=True, exist_ok=True)
            observed["_path"] = str(case_dir)
            write_quality_report(case_dir, None, observed)
            aggregate["cases"][case_name] = {
                "report": f"{case_name}/index.html",
                "json": f"{case_name}/report.json",
                "summary": observed["variants"],
            }
            continue
        task_results = {}
        for layout in ("channels", "topology"):
            task_dir = case_dir/"tasks"/layout
            task_dir.mkdir(parents=True, exist_ok=True)
            result_path = task_dir/"result.json"
            progress_path = task_dir/"progress.json"
            task_signature = hashlib.sha256(
                f"{case_signature}:{layout}".encode()
            ).hexdigest()
            completed = None if args.force else load_completed_task(
                result_path, requested_layout=layout,
                expected_signature=task_signature,
            )
            if completed is not None:
                task_results[layout] = completed
                continue
            remaining = min(
                args.task_timeout,
                case_deadline-time.monotonic(),
                benchmark_deadline-time.monotonic(),
            )
            if remaining <= 0:
                task_results[layout] = {
                    "status": "failed",
                    "requested_layout": layout,
                    "failure_stage": "timeout",
                    "error": "case or benchmark budget exhausted",
                }
                _write_json(result_path, task_results[layout])
                continue
            command = [
                sys.executable, str(Path(__file__).resolve()),
                "--worker", "--case", case_name, "--layout", layout,
                "--config", str(config_path), "--output", str(task_dir),
                "--progress", str(progress_path),
            ]
            (task_dir/"signature.txt").write_text(
                task_signature+"\n", encoding="utf-8"
            )
            task_results[layout] = run_worker_process(
                command, timeout=remaining,
                result_path=result_path, progress_path=progress_path,
            )
        observed = _assemble_task_report(case["graph"], case_dir, task_results)
        observed["_path"] = str(case_dir)
        signature_path.write_text(case_signature+"\n", encoding="utf-8")
        write_quality_report(case_dir, case["graph"], observed)
        if args.verify:
            _verify_variants(case, observed, args.cycles)
            write_quality_report(case_dir, case["graph"], observed)
        if args.spacing_comparison:
            comparison = {
                "adaptive": {
                    "selected": observed["variants"]["topology"].get(
                        "actual_placement_strategy"
                    ),
                    "metrics": observed["variants"]["topology"].get("metrics"),
                    "spacing": observed["variants"]["topology"].get(
                        "_debug", {}
                    ).get("topology", {}).get("spacing"),
                },
                **_isolated_spacing_comparison(
                    case_name, case["graph"], resolved.config, case_dir,
                    task_timeout=args.task_timeout,
                    deadline=case_deadline,
                ),
            }
            observed["spacing_comparison"] = comparison
            (case_dir/"spacing_comparison.json").write_text(
                json.dumps(comparison, indent=2)+"\n", encoding="utf-8"
            )
        summary = {
            name: {
                "topology_completion": variant.get("topology_completion"),
                "unavailable": variant.get("unavailable"),
                "metrics": variant.get("metrics"),
                "validation": variant.get("validation_status"),
                "cumulative_seconds": variant.get("cumulative_seconds"),
            }
            for name, variant in observed["variants"].items()
        }
        aggregate["cases"][case_name] = {
            "report": f"{case_name}/index.html",
            "json": f"{case_name}/report.json",
            "summary": summary,
        }
    (args.output/"report.json").write_text(
        json.dumps(aggregate, indent=2)+"\n", encoding="utf-8"
    )
    links = "".join(
        f'<li><a href="{escape(name)}/index.html">{escape(name)}</a></li>'
        for name in aggregate["cases"]
    )
    (args.output/"index.html").write_text(
        "<!doctype html><meta charset='utf-8'><title>Layout quality</title>"
        "<style>body{font:14px system-ui;margin:24px}</style>"
        "<h1>Layout quality observatory</h1>"
        "<p>Finite-cycle checks are simulations, not formal equivalence proofs.</p>"
        f"<ul>{links}</ul>",
        encoding="utf-8",
    )
    print(args.output/"index.html")
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--worker":
        raise SystemExit(_worker_main(sys.argv[2:]))
    raise SystemExit(main())
