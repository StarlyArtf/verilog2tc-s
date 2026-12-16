"""Compare synthesis variants against explicitly associated TC optimizer runs."""
import argparse
from configparser import ConfigParser, Error as ConfigError
from hashlib import sha256
import json
import math
from pathlib import Path
import re
from statistics import median

from .tc_layout_config import LAYOUT_MODES
from .tc_pin_map import pin_map

VARIANTS = {"O2": (2, False), "O2-field": (2, True),
            "Ofast": ("fast", False), "Ofast-field": ("fast", True)}


def hook_run(path, run):
    """IDs can repeat after restarting TC. Never combine separate compilations."""
    records = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        match = re.search(r"\b\d\d:\d\d:\d\d-(\d+)-(fdp|lazy|cfg|lcm(?:r?\d+|post)?|cond(?:full|fold|merge)?|gsa|stv|dce)\s+(.*)", line)
        if not match or int(match[1]) != int(run):
            continue
        fields = dict(re.findall(r"(\w+)=([^\s]+)", match[3]))
        if match[2] == "lazy" and fields.get("stage") != "exec":
            continue
        records.append((match[2], fields))
    if not records:
        raise ValueError(f"{path}: no optimizer results for run {run}")
    result = {"run": run, "fdp": [], "passes": []}
    for kind, fields in records:
        if kind in result and kind != "fdp":
            raise ValueError(f"{path}: repeated {kind} for run {run}, supply one session")
        if kind == "lazy":
            result[kind] = {"bytes": int(fields["bytes"])} if "bytes" in fields else {}
        elif kind == "cfg":
            result[kind] = fields
        else:
            result["passes"].append(dict(name=kind, fields=fields))
            if kind != "fdp":
                continue
            for group in fields.get("cand", "").split(";"):
                for token in group.split(","):
                    selected = re.fullmatch(r"\*(\d+)-(\d+)-(\d+)", token)
                    if selected:
                        cases, controls, duplicated = map(int, selected.groups())
                        result["fdp"].append(dict(mode=fields.get("mode"), cases=cases,
                                                  controls=controls, duplicated=duplicated))
    return result


def optimizer_profile(folder):
    """Read optimizer identity and active settings without loading the DLL."""
    ini = (folder / "opt.ini").read_bytes()
    config = ConfigParser(interpolation=None)
    config.read_string(ini.decode("utf-8-sig"))
    return dict(dll_sha256=sha256((folder / "compile.dll").read_bytes()).hexdigest(),
                ini_sha256=sha256(ini).hexdigest(),
                settings={s: dict(config[s]) for s in ("core", "opt") if s in config})


def compare(args):
    from .cli import compile_verilog_to_tc

    root = args.output
    variants, failures, seen = {}, {}, {}
    manifest = dict(top=args.top, target=args.target, layout=args.layout,
                    sources={str(f): sha256(f.read_bytes()).hexdigest() for f in args.verilog},
                    variants=variants, failures=failures)
    if args.optimizer:
        manifest["optimizer"] = optimizer_profile(args.optimizer)
    root.mkdir(parents=True, exist_ok=False)
    for name, (level, field) in VARIANTS.items():
        path = root / name / "circuit.data"
        try:
            stats = compile_verilog_to_tc(
                [str(f) for f in args.verilog], str(path), top_module=args.top,
                layout=args.layout, target=args.target, opt_level=level,
                field_decode=field, verify=args.verify, cycles=args.cycles,
                pins=args.pins, pin_mode="fixed" if args.pins else None,
                verbose=False, measure_player=True,
            )
            blob = path.read_bytes()
            digest = sha256(blob).hexdigest()
            cost = stats["optimizer"]["cost"]
            player = cost["player"]
            manifest["top"] = stats["top_module"]
            row = dict(sha256=digest, parts=stats["components"], player=player,
                       verified_cycles=stats.get("verification", {}).get("cycles_verified", 0),
                       kinds=stats["kind_counts"])
            if args.target == "foundry":
                row["pins"] = pin_map(blob)
            if digest in seen:
                row["identical_to"] = seen[digest]
            seen.setdefault(digest, name)
            variants[name] = row
            print(f"{name:12} parts={row['parts']} work={player.get('work', 'n/a')} "
                  f"fdp_score={player.get('fdp', {}).get('score', 'n/a')} "
                  f"linked_work={player.get('fdp', {}).get('linked_work', 'n/a')} "
                  f"lcm_work={player.get('lcm', {}).get('work', 'n/a')} "
                  f"sinkable={player.get('sinkable', 'n/a')} identical={row.get('identical_to', '-')}")
        except (ValueError, AssertionError, RuntimeError, OSError) as exc:
            failures[name] = str(exc)
            print(f"{name}: failed: {exc}")
    if variants and args.target == "foundry":
        reference = next(iter(variants.values()))["pins"]
        manifest["same_pins"] = all(row["pins"] == reference for row in variants.values())
        if not manifest["same_pins"]:
            print("Pin slots differ. Use --pins with a common circuit.data for in-place swaps.")
    template = {name: {"mhz": [], "log": None, "run": None} for name in seen.values()}
    for filename, data in (("variants.json", manifest), ("measurements.json", template)):
        (root / filename).write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return int(bool(failures))


def report(root):
    manifest = json.loads((root / "variants.json").read_text(encoding="utf-8-sig"))
    samples = json.loads((root / "measurements.json").read_text(encoding="utf-8-sig"))
    if not isinstance(samples, dict):
        raise ValueError("Expected measurements keyed by synthesis variant")
    rows = {}
    used_runs = set()
    for name, data in samples.items():
        if name not in VARIANTS or name not in manifest["variants"] or not isinstance(data, dict):
            raise ValueError(f"Invalid variant: {name}")
        blob = (root / name / "circuit.data").read_bytes()
        if sha256(blob).hexdigest() != manifest["variants"][name]["sha256"]:
            raise ValueError(f"{name}: circuit.data has changed")
        values = data.get("mhz", [])
        if not isinstance(values, list) or any(type(v) not in (int, float) or
                                               not math.isfinite(v) or v <= 0 for v in values):
            raise ValueError(f"{name}: expected positive MHz samples")
        row = rows[name] = dict(samples=len(values), median_mhz=median(values) if values else None)
        log, run = data.get("log"), data.get("run")
        if log is not None or run is not None:
            if not isinstance(log, str) or not log or not re.fullmatch(r"\d+", str(run)):
                raise ValueError(f"{name}: supply both log and run ID")
            key = ((root / log).resolve(), int(run))
            if key in used_runs:
                raise ValueError(f"{name}: optimizer run already assigned")
            used_runs.add(key)
            row["optimizer"] = hook_run(*key)
    measured = {k: r["median_mhz"] for k, r in rows.items() if r["samples"]}
    winners = []
    if len(measured) >= 2:
        winners = [k for k, value in measured.items() if value == max(measured.values())]
    return dict(variants=rows, fastest_measured=winners, failures=manifest["failures"],
                same_pins=manifest.get("same_pins"), optimizer=manifest.get("optimizer"))


def main(command, argv):
    parser = argparse.ArgumentParser(prog=f"verilog2tc {command}")
    if command == "sim-report":
        parser.add_argument("directory", type=Path)
    else:
        parser.add_argument("verilog", nargs="+", type=Path)
        parser.add_argument("-t", "--top")
        parser.add_argument("-o", "--output", required=True, type=Path, help="New comparison directory")
        parser.add_argument("-l", "--layout", choices=LAYOUT_MODES, default="pcl")
        parser.add_argument("--target", choices=("foundry", "architecture"), default="foundry")
        parser.add_argument("--optimizer", type=Path, help="Record compile.dll and opt.ini fingerprints")
        parser.add_argument("--pins", help="Lock all variants to the same Foundry pin file")
        parser.add_argument("--verify", action="store_true")
        parser.add_argument("-n", "--cycles", type=int, default=200)
    args = parser.parse_args(argv)
    try:
        if command == "sim-report":
            print(json.dumps(report(args.directory), indent=2, ensure_ascii=False))
            return 0
        if args.cycles < 1 or (args.pins and args.target != "foundry"):
            parser.error("Use positive cycles and only supply pins for Foundry")
        return compare(args)
    except (ValueError, KeyError, OSError, ConfigError) as exc:
        parser.error(str(exc))
