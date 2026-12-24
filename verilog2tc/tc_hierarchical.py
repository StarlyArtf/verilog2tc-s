"""Export elaborated modules as a Foundry hierarchy with an optional Architecture root."""

from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
import re

from .tc_auto_hierarchy import partition_netlist
from .tc_binary import parse_circuit_bytes, with_custom_id
from .tc_hierarchical_layout import (
    Chip, Instance, Port, _shape, _component_points, external_offset, prepare_module, render_module,
)
from .tc_hierarchy_pins import HierarchyPins, exported_pins, parent_sides
from .tc_ir import TCNetlist
from .tc_layout_config import HIERARCHY_MODES, LayoutConfig
from .tech_map import YosysToTCMapper


@dataclass
class Module:
    key: str
    name: str
    graph: TCNetlist
    clocks: set[str]
    chip: Chip
    children: list[tuple["Module", Instance]]
    blob: bytes
    layout: dict


@dataclass
class Export:
    top_path: Path
    definitions: dict[str, Path]
    graph: TCNetlist
    clocks: set[str]
    top_kind: str
    pin_maps: dict

    @property
    def architecture(self) -> Path | None:
        return self.top_path if self.top_kind == "architecture" else None


def _identity(*names: str) -> int:
    raw = hashlib.sha256("\x00".join(names).encode("utf-8")).digest()[:8]
    return (int.from_bytes(raw, "little") & ((1 << 62)-1)) or 1


def _display_name(key, module):
    if re.fullmatch(r"[A-Za-z0-9_-]+", key):
        return key
    raw = module.get("attributes", {}).get("hdlname", key).split()[-1]
    base = re.sub(r"[^A-Za-z0-9_-]", "_", raw).strip("_")[:48] or "module"
    return f"{base}-{hashlib.sha256(key.encode()).hexdigest()[:10]}"


def _module_ir(key, data, children, opt_level=2, field_decode=False, sync_read_overrides=None):
    ports = dict(data.get("ports", {}))
    child_names = {name for name, _, _ in children}
    module = {**data, "ports": ports,
              "cells": {name: c for name,c in data.get("cells",{}).items() if name not in child_names}}
    instances = []
    inherited_clock = set()
    for name, cell, child in children:
        links = cell["connections"]
        for clock in child.clocks:
            bits = links.get(clock, [])
            if len(bits) != 1 or not isinstance(bits[0], int):
                raise ValueError(f"{key}.{name}.{clock}: the child needs the shared clock input")
            inherited_clock.add(bits[0])
        proxies = {}
        physical = {label: (bundle, offset, width)
                    for bundle in child.graph.port_bundles.values() if bundle.name in links
                    for label, offset, width in bundle.chunks}
        for port in child.chip.ports:
            bundle, offset, width = physical[port.name]
            connection = links[bundle.name]
            if len(connection) != bundle.width or width != port.width or bundle.direction != port.direction:
                raise ValueError(f"{key}.{name}.{bundle.name}: invalid logical port connection")
            bits = connection[offset:offset+width]
            proxy = f"__tc_hier_{len(ports)}"
            while proxy in ports:
                proxy += "_"
            # Parent reads child outputs as sources and drives child inputs as sinks.
            ports[proxy] = {"direction": "input" if port.direction == "output" else "output", "bits": bits}
            proxies[port.name] = proxy
        instances.append((child, Instance(name, child.chip, proxies, _identity(key, name))))
    mapper = YosysToTCMapper(key, module, opt_level=opt_level, field_decode=field_decode,
                             sync_read_overrides=sync_read_overrides)
    mapper.clock_bits.update(inherited_clock)
    graph = mapper.map_module()
    if mapper.clock_bits and not mapper.clock_port_names:
        raise ValueError(f"{key}: derived or internal clocks cannot cross a module boundary")
    if any(p in mapper.clock_port_names for _, instance in instances for p in instance.proxies.values()):
        raise ValueError(f"{key}: a child data output cannot drive the shared clock")
    return graph, mapper.clock_port_names, instances


def _public_ports(specs, graph, children) -> tuple[Port, ...]:
    proxies = {label for _, instance in children for label in instance.proxies.values()}
    expected = {n["label"]: ("input" if n["kind"] == "cc_input" else "output", n["bits"]) for n in graph.nodes
                if n["kind"] in ("cc_input","cc_output") and n["label"] not in proxies}
    ports = tuple(
        Port(name, spec["direction"], spec["bits"], tuple(spec["slot"]))
        for name, spec in specs.items()
    )
    if ({p.name:(p.direction,p.width) for p in ports} != expected
            or len({p.offset for p in ports}) != len(ports)):
        raise ValueError(f"{graph.name}: incorrect public pin positions or widths")
    return ports


def expand_hierarchy(root: Module) -> TCNetlist:
    """Assemble the validated module netlists, reconnecting by port identity."""
    real = {}
    aliases = {}
    modules = {}
    graph = TCNetlist(root.key)
    root_proxies = {label for _, instance in root.children for label in instance.proxies.values()}
    graph.port_bundles = {name: bundle for name, bundle in root.graph.port_bundles.items()
                          if name not in root_proxies}

    def collect(module, scope, root_scope=False):
        modules[scope] = module
        keys = {n["label"]:n for n in module.graph.nodes if n["kind"] in ("cc_input","cc_output")}
        local_ports = {p.name for p in module.chip.ports}
        proxies = {label for _, instance in module.children for label in instance.proxies.values()}
        for n in module.graph.nodes:
            if n["label"] in proxies and n["kind"] in ("cc_input","cc_output"):
                continue
            if not root_scope and n["label"] in local_ports and n["kind"] in ("cc_input","cc_output"):
                continue
            real[scope,n["id"]] = n
        for child, instance in module.children:
            child_scope = (*scope, instance.name)
            child_ports = collect(child, child_scope)
            for port in child.chip.ports:
                child_pin = child_ports[port.name]
                parent = keys[instance.proxies[port.name]]
                if port.direction == "input":
                    aliases[child_scope,child_pin["id"]] = scope,parent["inputs"][0]
                else:
                    aliases[scope,parent["id"]] = child_scope,child_pin["inputs"][0]
        return keys

    collect(root, (), True)
    new_ids = {}
    for (scope, old), node in real.items():
        label = ".".join((*scope, node["label"])) if scope and node["label"] else node["label"]
        new_ids[scope,old] = graph._add(
            node["kind"], node["bits"], [], node["settings"], label,
            node["custom_string"], out_bits=node["out_bits"],
        )

    def resolve(key):
        visited = set()
        while key in aliases:
            if key in visited:
                raise ValueError(f"Combinational loop through module ports: {key}")
            visited.add(key)
            key = aliases[key]
        if key not in new_ids:
            raise ValueError(f"Unresolved hierarchical driver: {key}")
        return new_ids[key]

    for (scope, old), node in real.items():
        graph.nodes[new_ids[scope,old]]["inputs"] = [resolve((scope,n)) for n in node["inputs"]]
    for scope, module in modules.items():
        node_map = {old: new_ids[scope, old] for _, old in real if (scope, old) in new_ids}
        node_map.update({old: resolve((scope, old)) for alias_scope, old in aliases
                         if alias_scope == scope})
        for old, origin in module.graph.provenance.items():
            if (scope, old) in new_ids:
                graph.provenance[new_ids[scope, old]] = origin.copy()
        for cell, group in module.graph.mux_lowerings.items():
            graph.mux_lowerings[scope, cell] = group.remap(node_map)
        for cell, operation in module.graph.lowering_operations.items():
            graph.lowering_operations[scope, cell] = operation.remap(node_map)
        for group_id, group in module.graph.chunk_lowerings.items():
            graph.chunk_lowerings[scope, group_id] = group.remap(node_map)
    graph.validate_physical_widths()
    graph.topo_order()
    return graph


def _render_definition(logical, children, name, config, layout_mode, *, architecture=False,
                       pins=None, prepared=None, child=False):
    key = logical.name
    custom_id = 0 if architecture else _identity(name, key)
    try:
        blob, layout = render_module(
            logical, [instance for _, instance in children], custom_id,
            f"{name} / {key}", config, architecture=architecture, layout_mode=layout_mode,
            pins=pins, prepared=prepared,
        )
    except (AssertionError, RuntimeError, ValueError) as error:
        raise type(error)(f"{key}: {error}") from error
    ports = ()
    layout["optimizer"] = logical.optimizer_report
    body = None
    if not architecture:
        board = parse_circuit_bytes(blob, legacy_fallback=False)
        layout["pins"] = exported_pins(board, pins)
        ports = _public_ports(layout["pins"], logical, children)
        if child:
            # The same RTL can expose different pad offsets and even a different
            # order under another layout. Never bind a parent to that other shell.
            interface = sorted((p.name, p.direction, p.width, p.offset) for p in ports)
            custom_id = _identity(name, key, json.dumps([interface, sorted(board["dependencies"])]))
            blob = with_custom_id(blob, custom_id)
            chips = {inst.chip.id: inst.chip for _, inst in children}
            body = frozenset(external_offset(point) for part in board["components"]
                             if part["kind"] not in ("cc_input", "cc_output")
                             for point in _component_points(_shape(part, chips))) - {p.offset for p in ports}
            if not pins:
                # Keep the solid two-sided shell as a routing keepout too.
                # Sparse internal logic must not open holes through its face.
                shell = _shape({"kind": "custom", "pos": (0, 0), "custom_id": custom_id},
                               {custom_id: Chip(custom_id, ports)})
                body |= shell.body
            layout["body_cells"] = len(body)
    return Chip(custom_id, ports, body), blob, layout


def _validate_package(name, top_kind, layout_mode):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise ValueError("Hierarchy name must use letters, digits, underscores or hyphens")
    if top_kind not in ("architecture", "foundry"):
        raise ValueError(f"Unknown hierarchy top kind: {top_kind}")
    from .tc_layout_config import canonical_layout
    if canonical_layout(layout_mode) not in HIERARCHY_MODES:
        raise ValueError(f"Unknown hierarchy layout mode: {layout_mode}")


def export_hierarchy(design: dict, top: str, output: Path, name: str,
                     config: LayoutConfig | None = None, *, top_kind: str = "foundry",
                     layout_mode: str = "pcl", opt_level: int | str = 2,
                     field_decode: bool = False, pins: HierarchyPins | None = None,
                     sync_read_overrides=None) -> Export:
    """Export one definition per elaborated variant and a board or placeable root."""
    _validate_package(name, top_kind, layout_mode)
    config = config or LayoutConfig()
    pins = pins or HierarchyPins()
    modules = design["modules"]
    built = {}
    active = set()

    def build(key):
        if key in built:
            return built[key]
        if key in active:
            raise ValueError(f"Recursive module instance: {key}")
        active.add(key)
        data = modules[key]
        children = []
        for inst, cell in sorted(data.get("cells", {}).items()):
            kind = cell["type"]
            definition = modules.get(kind)
            if definition and not int(str(definition.get("attributes", {}).get("blackbox", "0")), 2):
                children.append((inst,cell,build(kind)))
        logical, clocks, instances = _module_ir(key, data, children, opt_level, field_decode,
                                                sync_read_overrides)
        architecture = key == top and top_kind == "architecture"
        chip, blob, layout = _render_definition(
            logical, instances, name, config, layout_mode, architecture=architecture,
            pins=pins.resolve(logical, instances, root=key == top, architecture=architecture),
            child=key != top,
        )
        built[key] = Module(key, _display_name(key, data), logical, clocks,
                            chip, instances, blob, layout)
        active.remove(key)
        return built[key]

    root = build(top)
    pins.check_keys(built, top)
    return _write_package(root, built, output, name, top_kind, "preserve")


def export_auto_hierarchy(graph, clocks, output, name, config, *, top_kind, layout_mode="pcl",
                          verbose=False, pins: HierarchyPins | None = None):
    """Package physical combinational partitions of a mapped, flat graph."""
    _validate_package(name, top_kind, layout_mode)
    root_graph, partitions = partition_netlist(graph)
    if verbose:
        print(f"Automatic hierarchy: {len(partitions)} instances from {len(graph.nodes)} TC nodes", flush=True)
    pins = pins or HierarchyPins()
    architecture = top_kind == "architecture"
    prepared = None
    if partitions:
        prepared = prepare_module(root_graph, 0 if architecture else _identity(name, root_graph.name),
                                  f"{name} / {root_graph.name}", config, top_kind, layout_mode)
    groups = {}
    for part in partitions:
        signature = tuple(
            (n["kind"], n["bits"], n["out_bits"], tuple(n["inputs"]), tuple(n["settings"]),
             n["custom_string"]) for n in part.graph.nodes
        )
        groups.setdefault(signature, []).append(part)

    built = {}
    owners = {}
    for group in groups.values():
        part = group[0]
        key = part.graph.name
        if verbose:
            print(f"  Routing {key} ({len(part.graph.nodes)} nodes including pins)", flush=True)
        requested = pins.resolve(part.graph, [], root=False)
        inferred = requested is None
        if inferred:
            requested = parent_sides(prepared, group)
        try:
            chip, blob, layout = _render_definition(part.graph, [], name, config, layout_mode, pins=requested, child=True)
        except (ValueError, AssertionError, RuntimeError) as error:
            if not inferred:
                raise
            chip, blob, layout = _render_definition(part.graph, [], name, config, layout_mode, child=True)
            layout["pin_fallback"] = str(error)
        layout["pin_source"] = ("default" if "pin_fallback" in layout else
                                "parent" if inferred else "explicit")
        child = Module(key, key, part.graph, set(), chip, [], blob, layout)
        built[key] = child
        for member in group:
            owners[member.graph.name] = child
    pins.check_keys(built, graph.name)
    instances = []
    for part in partitions:
        child = owners[part.graph.name]
        instances.append((child, Instance(part.graph.name, child.chip, part.proxies,
                                          _identity(graph.name, part.graph.name))))
    if verbose:
        print(f"  Routing {graph.name} with {len(instances)} custom instances", flush=True)
    chip, blob, layout = _render_definition(
        root_graph, instances, name, config, layout_mode, architecture=architecture,
        pins=pins.resolve(root_graph, instances, root=True, architecture=architecture), prepared=prepared,
    )
    root = Module(graph.name, name, root_graph, clocks, chip, instances, blob, layout)
    built[graph.name] = root
    return _write_package(root, built, output, name, top_kind, "auto")


def _write_package(root, built, output, name, top_kind, hierarchy):
    top = root.key
    verified = expand_hierarchy(root)
    scheme = output / "schematics"
    namespace = "verilog2tc"
    foundry = scheme / "foundry" / namespace / name
    definitions = {key: foundry / module.name / "circuit.data"
                   for key,module in built.items() if key != top}
    if top_kind == "architecture":
        top_path = scheme / "architecture" / namespace / name / "circuit.data"
    else:
        top_name = root.name
        used_names = {path.parent.name.casefold() for path in definitions.values()}
        while top_name.casefold() in used_names:
            top_name += "-top"
        top_path = foundry / top_name / "circuit.data"
    artifacts = [(top_path, root.blob), *((path,built[key].blob) for key,path in definitions.items())]
    manifest = {
        "target": top_kind, "hierarchy": hierarchy,
        "top": top, "top_kind": top_kind, "top_file": top_path.relative_to(output).as_posix(),
        "definitions": {
            key: {"file": path.relative_to(output).as_posix(), "custom_id": built[key].chip.id,
                  "ports": [vars(p) for p in built[key].chip.ports],
                  "port_bundles": {p.name: asdict(p) for p in built[key].graph.port_bundles.values()
                                   if {label for label, _, _ in p.chunks}
                                   <= {port.name for port in built[key].chip.ports}},
                  "layout": built[key].layout}
            for key,path in definitions.items()
        },
        "top_layout": root.layout,
        "top_port_bundles": {port.name: asdict(port) for port in verified.port_bundles.values()},
        "instances": {key: [{"name": i.name, "module": m.key, "custom_id": i.chip.id}
                            for m,i in module.children] for key,module in built.items()},
    }
    if top_kind == "architecture":
        manifest["architecture"] = manifest["top_file"]
    else:
        manifest["top_component"] = {
            "custom_id": root.chip.id, "ports": [vars(p) for p in root.chip.ports],
            "layout": root.layout,
        }
    artifacts.append((output/"hierarchy.json", (json.dumps(manifest, indent=2) + "\n").encode()))
    for path,_ in artifacts:
        if path.exists():
            raise FileExistsError(path)
    for path,blob in artifacts:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as file:
            file.write(blob)
    pin_maps = {"modules": {key: built[key].layout["pins"] for key in definitions}}
    if top_kind == "foundry":
        pin_maps["top"] = root.layout["pins"]
    return Export(top_path, definitions, verified, root.clocks, top_kind, pin_maps)
